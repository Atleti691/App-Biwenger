from datetime import datetime, timedelta
import secrets
import unicodedata
import logging
import re
from django.conf import settings

from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.hashers import check_password, make_password
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.core.mail import EmailMessage, EmailMultiAlternatives, get_connection
from django.template.loader import render_to_string
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from .forms import FirstPasswordChangeForm, LoginForm
from .models import CopaReySorteo, CorreoPenalizacionVIP
from .models import CambioRegistro, CodigoEmergenciaVIP, ContactoManager, JornadaRegistro, ManagerLiga, PartidoVIP, Sugerencia, UserAccess, VotoPartidoVIP, VotoSugerencia
from .services.openligadb import get_matches, get_preferred_team_logo, get_team_logo
from .journeys import included_through, journey_label, ordered_journeys
from .clause_data import missing_clause_details

logger = logging.getLogger(__name__)


def manager_account(manager):
    user = get_user_model().objects.filter(username__iexact=manager).first()
    if user is None and manager == 'Donatelo':
        user = get_user_model().objects.filter(username__iexact='eMCasa').first()
        if user is None:
            user = get_user_model().objects.filter(username__iexact='EM Casa').first()
    return user


def send_vip_penalty_links(request, partido, votes, kind='premio'):
    contacts = {(c.division, c.manager): c.email.strip() for c in ContactoManager.objects.exclude(email='')}
    connection = get_connection(fail_silently=False)
    sent = 0
    for vote in votes:
        email = contacts.get((vote.division, vote.manager))
        try:
            with transaction.atomic():
                attempt = CorreoPenalizacionVIP.objects.create(voto=vote, email=email or '', tipo=kind,
                    solicitado_por=request.user if request.user.is_authenticated else None,
                    estado='preparando' if email else 'sin_correo')
        except IntegrityError:
            if kind == 'ultimo_dia':
                continue  # Double clicks must not send the final reminder twice.
            raise
        if not email:
            continue
        token = signing.dumps({'partido': partido.id, 'division': vote.division, 'manager': vote.manager}, salt='vip-penalty')
        url = request.build_absolute_uri(f'/partidos-vip/penalizacion/{token}/')
        deadline_text = timezone.localtime(partido.fecha_limite_penalizaciones).strftime('%d/%m/%Y a las %H:%M') if partido.fecha_limite_penalizaciones else 'la fecha indicada por la administración'
        prefix = 'Últimas 24 horas para repartir tus puntos' if kind == 'ultimo_dia' else 'Recordatorio para repartir tus puntos' if kind == 'recordatorio' else 'Premio por acertar los goles'
        app_url = request.build_absolute_uri('/login/')
        message = EmailMultiAlternatives(subject=f'{prefix} — {partido.titulo}', body=(f'Hola {vote.manager}.\n\n¡Enhorabuena! Has acertado el número de goles de {partido.titulo}. Debes repartir exactamente 50 puntos de penalización entre uno o varios managers de tu división.\n\nPulsa aquí para votar y repartir tus puntos:\n{url}\n\nPlazo máximo: {deadline_text}. Solo podrás realizar esta elección una vez.\n\nTu liga, a un clic\nConsulta las clasificaciones, los resultados, los goles, tus cláusulas y los torneos. ¡Entra y sigue la liga!\nEntrar en la aplicación: {app_url}\n\nEste enlace de reparto es personal. No lo compartas.'), to=[email], connection=connection,
            headers={'X-Mailin-custom': f'vip_attempt:{attempt.referencia}'})
        message.attach_alternative(render_to_string('vip_penalty_email.html', {
            'manager': vote.manager, 'match_title': partido.titulo, 'division': vote.division,
            'vote_url': url, 'app_url': app_url, 'deadline': deadline_text, 'kind': kind,
        }), 'text/html')
        try:
            accepted = connection.send_messages([message]) or 0
            if accepted:
                # A webhook may already have confirmed delivery while SMTP was returning.
                CorreoPenalizacionVIP.objects.filter(pk=attempt.pk, estado='preparando').update(estado='enviado')
                sent += 1
            else:
                CorreoPenalizacionVIP.objects.filter(pk=attempt.pk, estado='preparando').update(estado='error', detalle='El servidor no aceptó el envío.')
        except Exception:
            logger.exception('Error enviando premio VIP: intento %s', attempt.pk)
            CorreoPenalizacionVIP.objects.filter(pk=attempt.pk, estado='preparando').update(estado='error', detalle='No se pudo confirmar el envío; revisa Brevo antes de reenviar.')
    return sent


def send_vip_position_winner_emails(request, partido, division, winner_position, votes):
    """Notify a division's winners once after its positioning average is known."""
    notified = list(partido.notificaciones_ganadores or [])
    if division in notified or not winner_position:
        return 0
    contacts = {(item.division, item.manager): item.email.strip() for item in ContactoManager.objects.exclude(email='')}
    statistics_url = request.build_absolute_uri('/estadisticas/partidos-vip/')
    messages = []
    for vote in votes:
        if vote.posicionamiento != winner_position:
            continue
        email = contacts.get((division, vote.manager))
        if not email:
            continue
        messages.append(EmailMessage(
            subject=f'¡Has ganado el posicionamiento! — {partido.titulo}',
            body=(
                f'Hola {vote.manager}.\n\n'
                f'¡Enhorabuena! Has ganado la media del posicionamiento del Partido VIP "{partido.titulo}" '
                f'en {division}. Tu premio neto por el posicionamiento es de 90 puntos.\n\n'
                f'Consulta aquí las estadísticas del Partido VIP:\n{statistics_url}\n\n'
                'Sigue jugando. Esperamos que te esté gustando mucho la experiencia y estamos abiertos a cualquier sugerencia.'
            ),
            to=[email],
        ))
    if not messages:
        return 0
    try:
        sent = get_connection(fail_silently=False).send_messages(messages)
    except Exception:
        logger.exception('No se pudieron enviar los avisos de ganadores VIP de %s', division)
        return 0
    if sent:
        notified.append(division)
        partido.notificaciones_ganadores = notified
        partido.save(update_fields=['notificaciones_ganadores'])
    return sent


def vip_adjustments_for_journey(jornada):
    adjustments = {}
    records = {}
    for record in JornadaRegistro.objects.filter(jornada=jornada).order_by('division', '-updated_at'):
        records.setdefault(record.division, record)
    base_points = {}
    for division, record in records.items():
        if not record.cerrada:
            continue
        for manager, row in (record.datos or {}).items():
            # La media del posicionamiento VIP se decide exclusivamente con Puntos APP.
            base_points[(division, manager)] = int(row.get('app') or 0)
    for partido in PartidoVIP.objects.filter(jornada=jornada, cerrado=True).prefetch_related('votos'):
        votes = list(partido.votos.all())
        for division in LEAGUE_MANAGERS:
            division_votes = [vote for vote in votes if vote.division == division]
            if records.get(division) and records[division].cerrada:
                groups = {'local': [], 'visitante': [], 'ninguno': []}
                for vote in division_votes:
                    if vote.posicionamiento in groups and (division, vote.manager) in base_points:
                        groups[vote.posicionamiento].append(base_points[(division, vote.manager)])
                averages = {key: (sum(values) / len(values) if values else None) for key, values in groups.items()}
                winner = ''
                valid_averages = {key: value for key, value in averages.items() if value is not None}
                if valid_averages:
                    best = max(valid_averages.values())
                    leaders = [key for key, value in valid_averages.items() if value == best]
                    winner = leaders[0] if len(leaders) == 1 else ''
                for vote in division_votes:
                    key = (division, vote.manager)
                    adjustments[key] = adjustments.get(key, 0) - 10
                    if winner and vote.posicionamiento == winner:
                        adjustments[key] += 100
            for vote in division_votes:
                penalties = vote.penalizaciones_objetivo or ({vote.objetivo_penalizacion: 50} if vote.objetivo_penalizacion else {})
                for target, points in penalties.items():
                    target_key = (division, target)
                    adjustments[target_key] = adjustments.get(target_key, 0) - int(points or 0)
    return adjustments


def vip_breakdown_for_journey(jornada, division):
    """Return the two visible VIP concepts for one division and journey."""
    partidos = PartidoVIP.objects.filter(jornada=jornada).prefetch_related('votos')
    has_vip = partidos.exists()
    positioning = {manager: 0 for manager in LEAGUE_MANAGERS.get(division, [])}
    penalties = {manager: 0 for manager in LEAGUE_MANAGERS.get(division, [])}
    if not has_vip:
        return False, positioning, penalties
    record = JornadaRegistro.objects.filter(jornada=jornada, division=division).order_by('-updated_at').first()
    division_closed = bool(record and record.cerrada)
    base_points = {}
    if division_closed:
        for manager, row in (record.datos or {}).items():
            # Quinielas, porras y penalizaciones no intervienen en esta media.
            base_points[manager] = int(row.get('app') or 0)
    for partido in partidos.filter(cerrado=True):
        votes = list(partido.votos.filter(division=division))
        groups = {'local': [], 'visitante': [], 'ninguno': []}
        if division_closed:
            for vote in votes:
                if vote.posicionamiento in groups and vote.manager in base_points:
                    groups[vote.posicionamiento].append(base_points[vote.manager])
        averages = {key: (sum(values) / len(values) if values else None) for key, values in groups.items()}
        winner = ''
        valid_averages = {key: value for key, value in averages.items() if value is not None}
        if valid_averages:
            best = max(valid_averages.values())
            leaders = [key for key, value in valid_averages.items() if value == best]
            winner = leaders[0] if len(leaders) == 1 else ''
        for vote in votes:
            if division_closed:
                positioning[vote.manager] = positioning.get(vote.manager, 0) - 10
                if winner and vote.posicionamiento == winner:
                    positioning[vote.manager] += 100
            distributed = vote.penalizaciones_objetivo or ({vote.objetivo_penalizacion: 50} if vote.objetivo_penalizacion else {})
            for target, points in distributed.items():
                penalties[target] = penalties.get(target, 0) - int(points or 0)
    return True, positioning, penalties

EDIT_DIVISIONS = {
    'Atleti69': {'*'},
}


def fixed_edit_divisions(username):
    """Return protected staff divisions without depending on username casing."""
    folded_username = (username or '').casefold()
    for fixed_username, divisions in EDIT_DIVISIONS.items():
        if fixed_username.casefold() == folded_username:
            return divisions
    return set()

LEAGUE_MANAGERS = {
    'Primera Divisi\u00f3n': ['AlexJulio','Rexza','C.D.F. Arrieritos','Gestafa FC','Golden Ball','Ivanetti',"Kabe's Team",'Maceda','Mouki','Munera City','Raul C','Real JR','I\u00f1igoool!!!!','Reventao','Tuercebotas','Llull Team','Pablo Cuevas','Joselillo81'],
    'Segunda Divisi\u00f3n': ['Marina','Kataki Villenero','Carbayon','At. Aviacion','Vendy','Goyo','Rocky Team','Ruben 1903ATM','Jackobo','Baetulo','FC Almog\u00e1vers','Re Creativo Igualadino','Rapido de Bouzas','Gasteiz United','Donatelo','Gabrielix de Asturin','Adrianpt260','SpartanAgain'],
    'Primera RFEF': ['Estefan\u00eda','Guerreros F.C','Pcotop Team','El Cabo','Checo21','C.D. Covadonga','CD Cayon','Resalso','Beagar13','Gsgg Team','Manuymarian',"Minuto 94'",'JAM F.C.','Litoscaboalles','Atleti69','Maicame'],
    'Segunda RFEF': ['Semela','Soar FC','UnaiRZ','Izan Navarro','JaviArsenal','Jose Mourinho','Mu\u00f1eko','Danilo77','Alex SC','K87','EmiGeta','A.A. Ponte Preta','Atletico Zaragoza','Peluso F.C.','Emilio Ramos','Sevi-21','Esta NFL No la Entiendo','Deckers'],
    'Liga Moeve': ['Titanes65','Antbariba','El Macho','Palacios FC','Real Oviedo','OskitarTeam','Jopehe95','Schalke Te meto','Caimans','Shaiel Afonso Rodriguez','RBN147','Ivan Diaz'],
}


def active_league_managers(season=2026):
    """Return the editable roster while preserving the established division order."""
    rows = list(ManagerLiga.objects.filter(season=season, activo=True).values_list('division', 'manager'))
    roster = {division: [] for division in LEAGUE_MANAGERS}
    active = {(division, manager) for division, manager in rows}
    for division, established_managers in LEAGUE_MANAGERS.items():
        roster[division].extend(manager for manager in established_managers if (division, manager) in active)
        additions = sorted(manager for row_division, manager in rows if row_division == division and manager not in established_managers)
        roster[division].extend(additions)
    return roster


def restore_fixed_staff_access(user, access):
    """Keep the administrator and original collaborators out of viewer mode."""
    fixed_staff = {username.casefold(): (username, divisions) for username, divisions in EDIT_DIVISIONS.items()}
    fixed_entry = fixed_staff.get(user.username.casefold())
    if user.username.casefold() == 'atleti69':
        expected_role = 'admin'
        expected_divisions = []
    elif fixed_entry:
        expected_role = 'collaborator'
        expected_divisions = sorted(fixed_entry[1] - {'*'})
    else:
        return access
    changed_fields = []
    if access.role != expected_role:
        access.role = expected_role
        changed_fields.append('role')
    if access.is_viewer:
        access.is_viewer = False
        changed_fields.append('is_viewer')
    if access.editable_divisions != expected_divisions:
        access.editable_divisions = expected_divisions
        changed_fields.append('editable_divisions')
    if changed_fields:
        access.save(update_fields=changed_fields)
    return access


def restore_all_fixed_staff_access():
    for username in EDIT_DIVISIONS:
        user = get_user_model().objects.filter(username__iexact=username).first()
        if user:
            access, _ = UserAccess.objects.get_or_create(user=user)
            restore_fixed_staff_access(user, access)


@login_required
def home(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if access.access_expires_at and access.access_expires_at <= timezone.now():
        logout(request)
        return redirect('/login/?expired=1')
    if access.must_change_password and request.GET.get('skip') != '1':
        return redirect('/cambiar-contrasena/')
    is_superadmin = request.user.username.casefold() == 'atleti69'
    can_switch_view = access.role in {'admin', 'collaborator'} and not access.is_viewer
    requested_view = request.GET.get('vista')
    if can_switch_view and requested_view in {'administrador', 'superadmin', 'usuario'}:
        request.session['home_view'] = 'administrador' if requested_view in {'administrador', 'superadmin'} else 'usuario'
    if not can_switch_view:
        request.session.pop('home_view', None)
    user_view = access.role == 'viewer' or (can_switch_view and request.session.get('home_view') == 'usuario')
    selected_menu = request.GET.get('menu', '')
    if selected_menu not in {'consulta', 'gestion'} or (selected_menu == 'gestion' and user_view):
        selected_menu = ''
    new_suggestions_count = Sugerencia.objects.filter(estado='nueva').count()
    return render(request, 'home.html', {
        'is_viewer': access.role == 'viewer',
        'user_view': user_view,
        'is_superadmin': is_superadmin,
        'can_switch_view': can_switch_view,
        'selected_menu': selected_menu,
        'is_admin': access.role == 'admin' and not user_view,
        'can_manage_vip': access.role in {'admin', 'collaborator'} and not access.is_viewer and not user_view,
        'new_suggestions_count': new_suggestions_count,
    })


@login_required
def journey_summary(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if access.access_expires_at and access.access_expires_at <= timezone.now():
        logout(request)
        return redirect('/login/?expired=1')
    divisions = ['Primera División', 'Segunda División', 'Primera RFEF', 'Segunda RFEF', 'Liga Moeve']
    journey_numbers = ordered_journeys()
    latest_records = {}
    records = JornadaRegistro.objects.filter(season=2026, division__in=divisions).order_by('-updated_at', '-pk')
    for record in records:
        latest_records.setdefault((record.jornada, record.division), record)
    counts = {'empty': 0, 'open': 0, 'pending': 0, 'closed': 0}
    rows = []
    clause_review = []
    for number in journey_numbers:
        states = []
        for division in divisions:
            record = latest_records.get((number, division))
            missing = missing_clause_details(record.datos) if record else []
            if missing:
                clause_review.append({'journey': journey_label(number), 'division': division,
                                     'closed': record.cerrada, 'managers': missing})
            if not record:
                key, label = 'empty', 'Sin rellenar'
                updated = None
            elif record.cerrada:
                key, label = 'closed', 'Cerrada'
                updated = record.updated_at
            elif record.datos:
                key, label = 'pending', 'Pendiente de cerrar'
                updated = record.updated_at
            else:
                key, label = 'open', 'Abierta'
                updated = record.updated_at
            counts[key] += 1
            states.append({'division': division, 'key': key, 'label': label, 'updated': updated})
        rows.append({'number': number, 'label': journey_label(number), 'states': states})
    return render(request, 'journey_summary.html', {
        'divisions': divisions,
        'rows': rows,
        'counts': counts,
        'clause_review': clause_review,
        'clause_review_managers': sum(len(item['managers']) for item in clause_review),
        'total': len(journey_numbers) * len(divisions),
    })


@login_required
def manage_managers(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if access.role != 'admin':
        return redirect('/')

    message = ''
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'add':
            manager = request.POST.get('manager', '').strip()
            division = request.POST.get('division', '').strip()
            try:
                season = int(request.POST.get('season', '2026'))
            except ValueError:
                season = 2026
            if manager and division in LEAGUE_MANAGERS:
                record, created = ManagerLiga.objects.update_or_create(
                    season=season, division=division, manager=manager,
                    defaults={'activo': True},
                )
                CambioRegistro.objects.create(
                    usuario=request.user, division=division, season=season, jornada=0,
                    accion='alta manager' if created else 'reactivar manager',
                    detalle={'manager': manager},
                )
                message = f'{manager} está activo en {division}.'
            else:
                message = 'Indica un nombre y una división válidos.'
        elif action in {'deactivate', 'reactivate'}:
            record = get_object_or_404(ManagerLiga, pk=request.POST.get('manager_id'))
            record.activo = action == 'reactivate'
            record.save(update_fields=['activo', 'actualizado'])
            CambioRegistro.objects.create(
                usuario=request.user, division=record.division, season=record.season, jornada=0,
                accion='reactivar manager' if record.activo else 'desactivar manager',
                detalle={'manager': record.manager},
            )
            message = f'{record.manager} ha sido {"reactivado" if record.activo else "desactivado"}. Su historial se conserva.'

    managers = ManagerLiga.objects.order_by('division', 'manager')
    return render(request, 'manage_managers.html', {
        'managers': managers,
        'divisions': LEAGUE_MANAGERS.keys(),
        'message': message,
        'current_season': 2026,
    })


def public_home(request):
    return render(request, 'public_home.html')


def build_suggestion_analysis(suggestion):
    votes = suggestion.votos.count()
    description = suggestion.descripcion.strip()
    category_difficulty = {
        'datos': 'Media', 'estadisticas': 'Media', 'vip': 'Alta',
        'torneos': 'Media', 'usuarios': 'Alta', 'otra': 'Por concretar',
    }
    score = min(votes, 5)
    score += 2 if len(description) >= 120 else 1 if len(description) >= 50 else 0
    score += 1 if suggestion.categoria != 'otra' else 0
    if score >= 6:
        priority = 'Alta'
        recommendation = 'Merece pasar a estudio: tiene apoyo y está suficientemente explicada.'
    elif score >= 3:
        priority = 'Media'
        recommendation = 'Tiene valor potencial. Conviene concretar alcance y comprobar cuántos usuarios la necesitan.'
    else:
        priority = 'Baja'
        recommendation = 'No se descarta, pero necesita más detalle o más apoyo antes de dedicarle desarrollo.'
    risks = {
        'datos': 'Puede afectar al guardado y a cálculos existentes; requiere pruebas con jornadas reales.',
        'estadisticas': 'Hay que comprobar que los nuevos cálculos sean comprensibles y no ralenticen la pantalla.',
        'vip': 'Puede afectar votaciones, cierres o puntuaciones; necesita reglas muy claras.',
        'torneos': 'Debe encajar con las reglas de clasificación y evitar duplicidades.',
        'usuarios': 'Afecta permisos o datos personales; requiere especial cuidado de seguridad.',
        'otra': 'El riesgo no puede valorarse bien hasta concretar mejor la propuesta.',
    }
    value = 'Aporta una mejora concreta a la experiencia de la liga.' if len(description) >= 50 else 'La idea puede ser útil, pero su beneficio necesita una explicación más concreta.'
    return priority, (
        f'Valor: {value}\n'
        f'Apoyo actual: {votes} voto{"s" if votes != 1 else ""}.\n'
        f'Dificultad estimada: {category_difficulty.get(suggestion.categoria, "Por concretar")}.\n'
        f'Riesgo principal: {risks.get(suggestion.categoria, risks["otra"])}\n'
        f'Recomendación: {recommendation}\n'
        'Nota: valoración orientativa; la decisión final corresponde a la administración.'
    )


@login_required
def suggestions(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    is_admin = access.role == 'admin'
    can_delete_all = access.role in {'admin', 'collaborator'}
    message = 'Sugerencia eliminada.' if request.GET.get('deleted') == '1' else ''
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'create':
            title = request.POST.get('title', '').strip()
            description = request.POST.get('description', '').strip()
            category = request.POST.get('category', 'otra')
            if title and description and category in dict(Sugerencia.CATEGORY_CHOICES):
                Sugerencia.objects.create(autor=request.user, titulo=title, descripcion=description, categoria=category, anonima=request.POST.get('anonymous') == '1')
                message = 'Sugerencia enviada. Gracias por ayudarnos a mejorar.'
            else:
                message = 'Escribe un título y explica la sugerencia.'
        elif action == 'vote':
            suggestion = get_object_or_404(Sugerencia, pk=request.POST.get('suggestion_id'))
            vote = VotoSugerencia.objects.filter(sugerencia=suggestion, usuario=request.user).first()
            if vote:
                vote.delete()
                message = 'Has retirado tu apoyo.'
            else:
                VotoSugerencia.objects.create(sugerencia=suggestion, usuario=request.user)
                message = 'Has apoyado esta sugerencia.'
        elif action == 'moderate' and is_admin:
            suggestion = get_object_or_404(Sugerencia, pk=request.POST.get('suggestion_id'))
            status = request.POST.get('status', 'nueva')
            if status in dict(Sugerencia.STATUS_CHOICES):
                suggestion.estado = status
                suggestion.respuesta = request.POST.get('response', '').strip()
                suggestion.save(update_fields=['estado', 'respuesta', 'actualizada'])
                message = 'Sugerencia actualizada.'
        elif action == 'analyze' and is_admin:
            suggestion = get_object_or_404(Sugerencia, pk=request.POST.get('suggestion_id'))
            priority, analysis = build_suggestion_analysis(suggestion)
            suggestion.prioridad_analisis = priority
            suggestion.analisis = analysis
            suggestion.analizada = timezone.now()
            suggestion.save(update_fields=['prioridad_analisis', 'analisis', 'analizada', 'actualizada'])
            message = 'Análisis de la sugerencia generado.'
        elif action == 'delete':
            suggestion = get_object_or_404(Sugerencia, pk=request.POST.get('suggestion_id'))
            if suggestion.autor_id == request.user.id or can_delete_all:
                suggestion.delete()
                message = 'Sugerencia eliminada.'
            else:
                message = 'No tienes permiso para eliminar esa sugerencia.'
    items = Sugerencia.objects.select_related('autor').annotate(vote_count=Count('votos'))
    user_votes = set(VotoSugerencia.objects.filter(usuario=request.user).values_list('sugerencia_id', flat=True))
    return render(request, 'suggestions.html', {'suggestions': items, 'user_votes': user_votes, 'is_admin': is_admin, 'can_delete_all': can_delete_all, 'categories': Sugerencia.CATEGORY_CHOICES, 'statuses': Sugerencia.STATUS_CHOICES, 'message': message})


@login_required
def delete_suggestion(request, suggestion_id):
    if request.method != 'POST':
        return redirect('/sugerencias/')
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    suggestion = get_object_or_404(Sugerencia, pk=suggestion_id)
    if suggestion.autor_id == request.user.id or access.role in {'admin', 'collaborator'}:
        suggestion.delete()
        return redirect('/sugerencias/?deleted=1')
    return redirect('/sugerencias/')


@login_required
def assistant_guide(request):
    return render(request, 'assistant_guide.html')


def contact_form(request):
    message = ''
    selected_division = request.POST.get('division', '')
    if request.method == 'POST':
        manager = request.POST.get('manager', '').strip()
        email = request.POST.get('email', '').strip()
        provincia = request.POST.get('provincia', '').strip()
        if selected_division in LEAGUE_MANAGERS and manager in LEAGUE_MANAGERS[selected_division] and email and provincia:
            ContactoManager.objects.update_or_create(division=selected_division, manager=manager, defaults={'email': email, 'provincia': provincia})
            message = 'Datos guardados correctamente. Muchas gracias.'
        else:
            message = 'Revisa la división, el manager, el correo y la provincia.'
    return render(request, 'contact_form.html', {'league_managers': LEAGUE_MANAGERS, 'message': message, 'selected_division': selected_division})


@login_required
def communications(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if request.user.username.casefold() != 'atleti69' and access.role != 'admin':
        return redirect('/')
    restore_all_fixed_staff_access()
    message = ''
    access_action_result = request.session.pop('access_action_result', None)
    if request.method == 'POST' and request.POST.get('action') == 'clear_access_expiry':
        with transaction.atomic():
            account = get_object_or_404(UserAccess.objects.select_for_update().select_related('user'),
                pk=request.POST.get('account_id'))
            if account.role != 'viewer' or account.user.username.casefold() in {name.casefold() for name in EDIT_DIVISIONS}:
                message = 'No se ha modificado esta cuenta: el botón está reservado a usuarios de solo consulta.'
            elif not account.user.is_active:
                message = 'La cuenta está desactivada. No se ha reactivado ni cambiado su caducidad.'
            elif account.access_expires_at:
                previous = account.access_expires_at.isoformat()
                account.access_expires_at = None
                account.save(update_fields=['access_expires_at'])
                CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='quitar caducidad de acceso',
                    detalle={'usuario': account.user.username, 'caducidad_anterior': previous,
                             'caducidad_nueva': None, 'perfil_y_contrasena_conservados': True})
                message = f'Acceso de {account.user.username} sin caducidad. Se conservan su contraseña y su perfil de solo consulta.'
            else:
                message = f'{account.user.username} ya tiene acceso sin caducidad.'
    elif request.method == 'POST' and request.POST.get('action') == 'reset_viewer_access':
        contact = get_object_or_404(ContactoManager, pk=request.POST.get('contact_id'))
        user = manager_account(contact.manager)
        if not user:
            message = f'Todavía no existe una cuenta para {contact.manager}.'
        else:
            account, _ = UserAccess.objects.get_or_create(user=user)
            account = restore_fixed_staff_access(user, account)
            if account.role != 'viewer' or user.username.casefold() in {name.casefold() for name in EDIT_DIVISIONS}:
                message = 'No se ha modificado la contraseña: esta cuenta pertenece a un administrador o colaborador protegido.'
            elif not contact.email.strip():
                message = f'{contact.manager} no tiene correo registrado.'
            else:
                alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'
                initial_password = ''.join(secrets.choice(alphabet) for _ in range(10))
                previous_password = user.password
                previous_email = user.email
                previous_must_change = account.must_change_password
                user.set_password(initial_password)
                user.email = contact.email.strip()
                user.save(update_fields=['password', 'email'])
                account.must_change_password = True
                account.save(update_fields=['must_change_password'])
                login_url = request.build_absolute_uri('/login/')
                try:
                    sent = EmailMessage(
                        subject='Nueva contraseña temporal — Liga Amigos XI',
                        body=(f'Hola {contact.manager}.\n\nSe ha generado una nueva contraseña temporal para tu cuenta.\n\n'
                              f'Usuario: {user.username}\nContraseña temporal: {initial_password}\nAcceso: {login_url}\n\n'
                              'La contraseña anterior ya no funciona. Al entrar tendrás que elegir una contraseña nueva.'),
                        to=[contact.email.strip()],
                    ).send(fail_silently=False)
                except Exception:
                    logger.exception('No se pudo reenviar el acceso de consulta a %s', contact.manager)
                    sent = 0
                if not sent:
                    user.password = previous_password
                    user.email = previous_email
                    user.save(update_fields=['password', 'email'])
                    account.must_change_password = previous_must_change
                    account.save(update_fields=['must_change_password'])
                CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='regenerar acceso de consulta', detalle={'manager': contact.manager, 'correo_enviado': bool(sent)})
                message = (f'Nueva contraseña enviada a {contact.manager}.' if sent else
                           f'No se pudo enviar el correo a {contact.manager}; se ha conservado su contraseña anterior.')
        access_action_result = {
            'contact_id': contact.id,
            'ok': message.startswith('Nueva contraseña enviada'),
            'message': message,
            'temporary_password': initial_password if 'initial_password' in locals() and sent else '',
        }
        request.session['access_action_result'] = access_action_result
        target_anchor = 'temporary-password-card' if access_action_result['temporary_password'] else f'access-row-{contact.id}'
        return redirect(f'/comunicaciones/#{target_anchor}')
    elif request.method == 'POST' and request.POST.get('action') == 'create_viewer_one':
        contact = get_object_or_404(ContactoManager, pk=request.POST.get('contact_id'))
        if not contact.email.strip():
            return JsonResponse({'ok': False, 'manager': contact.manager, 'error': 'No tiene correo registrado'}, status=400)
        user = manager_account(contact.manager)
        user_created = user is None
        if user:
            account = UserAccess.objects.filter(user=user).first()
            if account:
                restore_fixed_staff_access(user, account)
                return JsonResponse({'ok': True, 'manager': contact.manager, 'status': 'existing', 'email_sent': False})
            previous_password = user.password
            previous_email = user.email
        else:
            user = get_user_model().objects.create_user(username=contact.manager, email=contact.email)
        alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'
        initial_password = ''.join(secrets.choice(alphabet) for _ in range(10))
        user.set_password(initial_password)
        user.email = contact.email.strip()
        user.save(update_fields=['password', 'email'])
        account = UserAccess.objects.create(user=user, must_change_password=True, is_viewer=True, role='viewer', editable_divisions=[])
        login_url = request.build_absolute_uri('/login/')
        try:
            sent = EmailMessage(
                subject='Acceso de consulta — Liga Amigos XI',
                body=(f'Hola {contact.manager}.\n\nYa tienes acceso de consulta a Liga Amigos XI.\n\n'
                      f'Usuario: {user.username}\nContraseña inicial: {initial_password}\nAcceso: {login_url}\n\n'
                      'Al entrar tendrás que cambiar la contraseña. Tu perfil solo permite consultar estadísticas y el mapa de procedencia.'),
                to=[contact.email.strip()],
            ).send(fail_silently=False)
        except Exception:
            logger.exception('No se pudo enviar el acceso de consulta a %s', contact.manager)
            sent = 0
        if not sent:
            if user_created:
                user.delete()
            else:
                account.delete()
                user.password = previous_password
                user.email = previous_email
                user.save(update_fields=['password', 'email'])
            return JsonResponse({'ok': False, 'manager': contact.manager, 'error': 'No se pudo enviar el correo. La cuenta queda pendiente para poder reintentarlo.'}, status=502)
        CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='crear acceso de consulta', detalle={'manager': contact.manager, 'correo_enviado': True})
        return JsonResponse({'ok': True, 'manager': contact.manager, 'status': 'created', 'email_sent': True})
    elif request.method == 'POST' and request.POST.get('action') == 'create_viewers':
        created_count = sent_count = skipped_count = 0
        login_url = request.build_absolute_uri('/login/')
        access_messages = []
        for contact in ContactoManager.objects.exclude(email='').order_by('division', 'manager'):
            existing_user = manager_account(contact.manager)
            if existing_user:
                existing_access, _ = UserAccess.objects.get_or_create(user=existing_user)
                restore_fixed_staff_access(existing_user, existing_access)
                skipped_count += 1
                continue
            alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'
            initial_password = ''.join(secrets.choice(alphabet) for _ in range(10))
            user = get_user_model().objects.create_user(username=contact.manager, email=contact.email, password=initial_password)
            UserAccess.objects.create(user=user, must_change_password=True, is_viewer=True, role='viewer', editable_divisions=[])
            created_count += 1
            access_messages.append(EmailMessage(
                subject='Acceso de consulta — Liga Amigos XI',
                body=(f'Hola {contact.manager}.\n\nYa tienes acceso de consulta a Liga Amigos XI.\n\n'
                      f'Usuario: {contact.manager}\nContraseña inicial: {initial_password}\nAcceso: {login_url}\n\n'
                      'Al entrar tendrás que cambiar la contraseña. Tu perfil solo permite consultar estadísticas y el mapa de procedencia.'),
                to=[contact.email],
            ))
        if access_messages:
            try:
                sent_count = get_connection(fail_silently=False).send_messages(access_messages) or 0
            except Exception:
                logger.exception('No se pudieron enviar los accesos de consulta')
        CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='crear accesos de consulta', detalle={'creados': created_count, 'correos_enviados': sent_count, 'existentes': skipped_count})
        message = f'Se crearon {created_count} cuentas de consulta y se enviaron {sent_count} correos.'
        if skipped_count:
            message += f' Se conservaron {skipped_count} cuentas que ya existían.'
        if sent_count < created_count:
            message += f' No se pudieron enviar {created_count - sent_count} correos; puedes asignarles una contraseña nueva desde Gestionar colaboradores.'
    elif request.method == 'POST':
        contact = get_object_or_404(ContactoManager, pk=request.POST.get('contact_id'))
        email = request.POST.get('email', '').strip()
        provincia = request.POST.get('provincia', '').strip()
        if email and provincia:
            contact.email = email
            contact.provincia = provincia
            contact.save(update_fields=['email', 'provincia', 'actualizado'])
            message = f'Datos de {contact.manager} actualizados correctamente.'
        else:
            message = 'El correo y la provincia son obligatorios.'
    contacts = {(item.division, item.manager): item for item in ContactoManager.objects.all()}
    app_accounts = {account.user.username.casefold(): account for account in UserAccess.objects.select_related('user')}
    legacy_account = app_accounts.get('emcasa') or app_accounts.get('em casa')
    if legacy_account:
        app_accounts.setdefault('donatelo', legacy_account)
    rows = [{'division': division, 'manager': manager, 'contact': contacts.get((division, manager)), 'app_account': app_accounts.get(manager.casefold())} for division, managers in active_league_managers().items() for manager in managers]
    for row in rows:
        account = row['app_account']
        row['access_expired'] = bool(account and account.access_expires_at and account.access_expires_at <= timezone.now())
    completed = sum(1 for row in rows if row['contact'] and row['contact'].email.strip())
    total = len(rows)
    completed_percentage = round(completed * 100 / total) if total else 0
    pending_accounts = [{'id': row['contact'].id, 'manager': row['manager']} for row in rows if row['contact'] and not row['app_account']]
    share_url = request.build_absolute_uri('/actualizar-contacto/')
    return render(request, 'communications.html', {'rows': rows, 'share_url': share_url, 'completed': completed, 'total': total, 'completed_percentage': completed_percentage, 'pending_accounts': pending_accounts, 'message': message, 'access_action_result': access_action_result})


@login_required
def vip_matches(request, management=False):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    protected_divisions = fixed_edit_divisions(request.user.username)
    assigned_divisions = set(access.editable_divisions or [])
    can_manage = access.role in {'admin', 'collaborator'} and not access.is_viewer
    if management and not can_manage:
        return HttpResponseForbidden('La gestión de partidos VIP está reservada a los administradores.')
    if request.method == 'POST' and not management:
        return HttpResponseForbidden('Esta pantalla es de consulta. Utiliza Gestión de la liga para administrar partidos VIP.')
    is_admin = management and (request.user.username.casefold() == 'atleti69' or access.role == 'admin')
    can_create_vip = management and can_manage
    can_follow_vip = management and can_manage
    message = ''
    emergency_code_info = None
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create' and can_create_vip:
            try:
                local = request.POST.get('equipo_local', '').strip()
                visitante = request.POST.get('equipo_visitante', '').strip()
                PartidoVIP.objects.create(
                    titulo=request.POST.get('titulo', '').strip(),
                    jornada=max(1, min(38, int(request.POST['jornada']))),
                    equipo_local=local,
                    equipo_visitante=visitante,
                    escudo_local=request.POST.get('escudo_local', '').strip() or get_team_logo(local),
                    escudo_visitante=request.POST.get('escudo_visitante', '').strip() or get_team_logo(visitante),
                    fecha_cierre=timezone.make_aware(__import__('datetime').datetime.fromisoformat(request.POST['fecha_cierre'])),
                    fecha_limite_penalizaciones=timezone.make_aware(datetime.fromisoformat(request.POST['fecha_limite_penalizaciones'])),
                )
                message = 'Partido VIP creado.'
            except (ValueError, KeyError):
                message = 'Revisa los datos y la fecha del partido.'
        elif action == 'edit_badges' and can_create_vip:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'))
            badges = {field: request.POST.get(field, '').strip()
                      for field in ('escudo_local', 'escudo_visitante')}
            try:
                for value in badges.values():
                    URLValidator(schemes=['http', 'https'])(value)
                    if len(value) > PartidoVIP._meta.get_field('escudo_local').max_length:
                        raise ValidationError('El enlace es demasiado largo.')
            except ValidationError:
                message = 'Revisa los enlaces de los escudos: deben ser direcciones http o https válidas.'
            else:
                with transaction.atomic():
                    PartidoVIP.objects.filter(pk=partido.pk).update(**badges)
                    CambioRegistro.objects.create(usuario=request.user, jornada=partido.jornada or 0,
                        accion='editar escudos VIP', detalle={'partido': partido.pk, **badges})
                message = 'Escudos del partido VIP actualizados. Los votos y resultados no han cambiado.'
        elif action == 'correct_vip_goals' and is_admin and request.user.username.casefold() == 'atleti69':
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'), cerrado=True)
            voto = get_object_or_404(VotoPartidoVIP, partido=partido, pk=request.POST.get('vote_id'))
            nuevo = request.POST.get('pronostico_goles', '')
            if nuevo not in dict(VotoPartidoVIP.GOAL_CHOICES):
                message = 'Selecciona un pronóstico de goles válido.'
            elif voto.objetivo_penalizacion or voto.penalizaciones_objetivo:
                message = 'Este voto ya tiene un reparto de puntos y no se puede corregir.'
            elif nuevo == voto.pronostico_goles:
                message = 'El pronóstico ya estaba registrado con ese valor.'
            else:
                with transaction.atomic():
                    anterior = voto.pronostico_goles
                    voto.pronostico_goles = nuevo
                    voto.save(update_fields=['pronostico_goles', 'actualizado'])
                    CambioRegistro.objects.create(usuario=request.user, division=voto.division,
                        jornada=partido.jornada or 0, accion='corregir goles voto VIP',
                        detalle={'partido': partido.pk, 'manager': voto.manager, 'anterior': anterior, 'nuevo': nuevo})
                message = f'Pronóstico de {voto.manager} corregido. Su posicionamiento no ha cambiado.'
        elif action == 'manual_vote' and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'))
            division = request.POST.get('division', '')
            manager = request.POST.get('manager', '')
            posicionamiento = request.POST.get('posicionamiento', '')
            pronostico = request.POST.get('pronostico_goles', '')
            existing = partido.votos.filter(division=division, manager=manager).first()
            voting_finished = partido.cerrado or timezone.now() > partido.fecha_cierre
            valid_identity = manager in LEAGUE_MANAGERS.get(division, [])
            valid_choices = posicionamiento in dict(VotoPartidoVIP.POSITION_CHOICES) and pronostico in dict(VotoPartidoVIP.GOAL_CHOICES)
            if not voting_finished:
                message = 'El voto manual solo se puede registrar cuando haya terminado la votación.'
            elif existing:
                message = f'{manager} ya votó. Una votación cerrada no se puede modificar.'
            elif not valid_identity or not valid_choices:
                message = 'Revisa el manager y las opciones del voto manual.'
            else:
                VotoPartidoVIP.objects.create(partido=partido, division=division, manager=manager, posicionamiento=posicionamiento, pronostico_goles=pronostico, origen='manual', registrado_por=request.user)
                CambioRegistro.objects.create(usuario=request.user, division=division, jornada=0, accion='registrar voto VIP manual', detalle={'partido': partido.id, 'manager': manager, 'posicionamiento': posicionamiento, 'pronostico_goles': pronostico})
                message = f'Voto de {manager} guardado manualmente.'
        elif action == 'close' and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'))
            partido.goles_reales = max(0, int(request.POST.get('goles_reales', 0)))
            partido.cerrado = True
            partido.save(update_fields=['goles_reales', 'cerrado'])
            winners = list(partido.votos.filter(pronostico_goles=partido.opcion_goles_real, objetivo_penalizacion='', penalizaciones_objetivo={}))
            try:
                sent = send_vip_penalty_links(request, partido, winners)
                message = f'Partido cerrado. Hay {len(winners)} acertantes y se enviaron {sent} correos para elegir la penalización.'
            except Exception:
                logger.exception('No se pudieron enviar los premios VIP de %s', partido.titulo)
                message = f'Partido cerrado. Hay {len(winners)} acertantes, pero no se pudieron enviar sus correos.'
        elif action == 'update_match_details' and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'))
            score = request.POST.get('resultado', '').strip()
            score_match = re.fullmatch(r'(\d{1,2})\s*[–-]\s*(\d{1,2})', score)
            if not score_match:
                message = 'Introduce el marcador con el formato local–visitante, por ejemplo 1–2.'
            elif partido.cerrado and partido.goles_reales is not None and sum(map(int, score_match.groups())) != partido.goles_reales:
                message = 'El marcador no coincide con los goles totales ya calculados. No se han cambiado datos ni premios.'
            else:
                with transaction.atomic():
                    partido.resultado = '–'.join(score_match.groups())
                    partido.goleadores = request.POST.get('goleadores', '').strip()
                    partido.save(update_fields=['resultado', 'goleadores'])
                    CambioRegistro.objects.create(usuario=request.user, jornada=partido.jornada or 0,
                        accion='editar marcador VIP', detalle={'partido': partido.pk,
                            'resultado': partido.resultado, 'goleadores': partido.goleadores})
                message = f'Resultado y goleadores de {partido.titulo} actualizados.'
        elif action in ('remind_penalty', 'remind_penalty_last_day') and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'), cerrado=True)
            winners = list(partido.votos.filter(pronostico_goles=partido.opcion_goles_real, objetivo_penalizacion='', penalizaciones_objetivo={}))
            remaining = partido.fecha_limite_penalizaciones - timezone.now() if partido.fecha_limite_penalizaciones else None
            if remaining is not None and remaining <= timedelta(0):
                message = 'El plazo de reparto ha terminado. No se enviaron recordatorios.'
            elif action == 'remind_penalty_last_day' and (remaining is None or remaining > timedelta(days=1)):
                message = 'El recordatorio del último día solo se puede enviar durante las últimas 24 horas del plazo.'
            else:
                try:
                    sent = send_vip_penalty_links(request, partido, winners,
                        kind='ultimo_dia' if action == 'remind_penalty_last_day' else 'recordatorio')
                    message = f'Recordatorio enviado a {sent} de {len(winners)} acertantes pendientes. Consulta el estado individual del correo.'
                except Exception:
                    logger.exception('No se pudieron recordar los premios VIP de %s', partido.titulo)
                    message = 'No se pudieron enviar los recordatorios a los acertantes.'
        elif action == 'manual_penalty' and can_follow_vip:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'), cerrado=True)
            division = request.POST.get('division', '')
            manager = request.POST.get('manager', '')
            can_edit_division = is_admin or division in assigned_divisions or division in protected_divisions
            vote = get_object_or_404(
                VotoPartidoVIP,
                partido=partido,
                division=division,
                manager=manager,
                pronostico_goles=partido.opcion_goles_real,
            )
            targets = [name for name in LEAGUE_MANAGERS.get(division, []) if name != manager]
            allocations = {}
            invalid_amount = False
            for index, target in enumerate(targets):
                raw = request.POST.get(f'points_{index}', '0').strip() or '0'
                try:
                    points = int(raw)
                except ValueError:
                    invalid_amount = True
                    break
                if points < 0 or points > 50:
                    invalid_amount = True
                    break
                if points:
                    allocations[target] = points
            received = {name: 0 for name in targets}
            for other_vote in VotoPartidoVIP.objects.filter(partido=partido, division=division).exclude(pk=vote.pk):
                penalties = other_vote.penalizaciones_objetivo or ({other_vote.objetivo_penalizacion: 50} if other_vote.objetivo_penalizacion else {})
                for target, points in penalties.items():
                    received[target] = received.get(target, 0) + int(points or 0)
            if not can_edit_division:
                message = 'No tienes permisos para registrar repartos de esa división.'
            elif partido.fecha_limite_penalizaciones and timezone.now() > partido.fecha_limite_penalizaciones:
                message = 'El plazo para repartir puntos de este Partido VIP ya ha terminado.'
            elif vote.penalizaciones_objetivo or vote.objetivo_penalizacion:
                message = f'{manager} ya tiene registrado su reparto y no se ha modificado.'
            elif invalid_amount or sum(allocations.values()) != 50:
                message = 'El reparto manual debe sumar exactamente 50 puntos.'
            elif any(received.get(target, 0) + points > 150 for target, points in allocations.items()):
                message = 'El reparto supera el máximo de 150 puntos que puede recibir un manager.'
            else:
                with transaction.atomic():
                    locked_vote = VotoPartidoVIP.objects.select_for_update().get(pk=vote.pk)
                    if locked_vote.penalizaciones_objetivo or locked_vote.objetivo_penalizacion:
                        message = f'{manager} ya tenía un reparto registrado.'
                    else:
                        locked_vote.penalizaciones_objetivo = allocations
                        locked_vote.save(update_fields=['penalizaciones_objetivo', 'actualizado'])
                        CambioRegistro.objects.create(
                            usuario=request.user,
                            division=division,
                            jornada=partido.jornada or 0,
                            accion='registrar reparto VIP manual',
                            detalle={'partido': partido.id, 'manager': manager, 'reparto': allocations},
                        )
                        message = f'Reparto manual de {manager} guardado correctamente.'
        elif action == 'reset_penalty' and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'), cerrado=True)
            vote = get_object_or_404(
                VotoPartidoVIP,
                partido=partido,
                division=request.POST.get('division', ''),
                manager=request.POST.get('manager', ''),
            )
            vote.objetivo_penalizacion = ''
            vote.penalizaciones_objetivo = {}
            vote.save(update_fields=['objetivo_penalizacion', 'penalizaciones_objetivo', 'actualizado'])
            CambioRegistro.objects.create(
                usuario=request.user,
                division=vote.division,
                jornada=partido.jornada or 0,
                accion='reiniciar reparto de penalización VIP',
                detalle={'partido': partido.id, 'manager': vote.manager},
            )
            try:
                sent = send_vip_penalty_links(request, partido, [vote])
                message = f'Reparto de {vote.manager} reiniciado. Se ha enviado {sent} correo con un nuevo enlace.'
            except Exception:
                logger.exception('No se pudo reenviar el premio VIP a %s', vote.manager)
                message = f'Reparto de {vote.manager} reiniciado, pero no se pudo enviar el correo.'
        elif action == 'remind' and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'))
            voted = set(partido.votos.values_list('division', 'manager'))
            pending_contacts = [c for c in ContactoManager.objects.exclude(email='') if (c.division, c.manager) not in voted]
            recipients = list({contact.email.strip().lower(): contact.email.strip() for contact in pending_contacts}.values())
            if recipients:
                try:
                    connection = get_connection(fail_silently=False)
                    vote_url = request.build_absolute_uri(f'/partidos-vip/votar/{partido.id}/')
                    messages = [EmailMessage(subject=f'Recordatorio — {partido.titulo}', body=f'Aún no has votado en {partido.titulo}. Participa aquí: {vote_url}', to=[recipient], connection=connection) for recipient in recipients]
                    sent_count = connection.send_messages(messages)
                except Exception:
                    logger.exception('No se pudo enviar el recordatorio VIP de %s', partido.titulo)
                    sent_count = 0
                failed_count = len(recipients) - sent_count
                if sent_count and not failed_count:
                    message = f'Recordatorio enviado individualmente a {sent_count} usuarios pendientes.'
                elif sent_count:
                    message = f'Se enviaron {sent_count} recordatorios y fallaron {failed_count}. Revisa Brevo y los registros de Render.'
                else:
                    message = 'No se pudo enviar el recordatorio. Revisa los registros de Render y vuelve a intentarlo.'
            else:
                message = 'No hay usuarios pendientes con correo registrado.'
        elif action == 'emergency_code' and is_admin:
            partido = get_object_or_404(PartidoVIP, pk=request.POST.get('partido_id'), cerrado=False)
            division = request.POST.get('division', '')
            manager = request.POST.get('manager', '')
            if timezone.now() > partido.fecha_cierre:
                message = 'La votación ya ha terminado. Utiliza la opción de introducir voto manual para quienes no hayan votado.'
            elif manager not in LEAGUE_MANAGERS.get(division, []):
                message = 'No se ha podido identificar al manager seleccionado.'
            elif partido.votos.filter(division=division, manager=manager).exists():
                message = f'{manager} ya ha votado en este partido.'
            else:
                CodigoEmergenciaVIP.objects.filter(
                    partido=partido, division=division, manager=manager, proposito='votar', usado__isnull=True
                ).update(caduca=timezone.now())
                emergency_code = f'{secrets.randbelow(1000000):06d}'
                CodigoEmergenciaVIP.objects.create(
                    partido=partido,
                    division=division,
                    manager=manager,
                    codigo_hash=make_password(emergency_code),
                    proposito='votar',
                    caduca=timezone.now() + timedelta(minutes=15),
                    creado_por=request.user,
                )
                emergency_code_info = {
                    'partido_id': partido.id,
                    'division': division,
                    'manager': manager,
                    'code': emergency_code,
                }
                message = f'CÓDIGO DE EMERGENCIA · {manager} · {division}: {emergency_code} · Caduca en 15 minutos y solo puede usarse una vez.'
    partidos = list(PartidoVIP.objects.prefetch_related('votos__correos_penalizacion' if management else 'votos').order_by('-creado'))
    active_identities = {(division, manager) for division, managers in active_league_managers().items() for manager in managers}
    for partido in partidos:
        manager_points = {}
        registros_jornada = JornadaRegistro.objects.filter(jornada=partido.jornada) if partido.jornada else JornadaRegistro.objects.none()
        for registro in registros_jornada:
            for manager, row in (registro.datos or {}).items():
                manager_points[(registro.division, manager)] = int(row.get('app') or 0)
        partido.puntos_jornada_disponibles = bool(partido.jornada) and all(
            registros_jornada.filter(division=division, cerrada=True).exists() for division in LEAGUE_MANAGERS
        )
        logo_fields = []
        preferred_local = get_preferred_team_logo(partido.equipo_local)
        preferred_visitante = get_preferred_team_logo(partido.equipo_visitante)
        if not partido.escudo_local:
            partido.escudo_local = preferred_local or get_team_logo(partido.equipo_local)
            logo_fields.append('escudo_local')
        if not partido.escudo_visitante:
            partido.escudo_visitante = preferred_visitante or get_team_logo(partido.equipo_visitante)
            logo_fields.append('escudo_visitante')
        if management and logo_fields and (partido.escudo_local or partido.escudo_visitante):
            partido.save(update_fields=logo_fields)
        partido.vote_url = request.build_absolute_uri(f'/partidos-vip/votar/{partido.id}/')
        partido.votacion_finalizada = partido.cerrado or timezone.now() > partido.fecha_cierre
        partido.participantes = partido.votos.count()
        # Keep any past voter in the denominator even after a manager is retired.
        voter_identities = {(vote.division, vote.manager) for vote in partido.votos.all()}
        partido.total_managers = len(active_identities | voter_identities)
        partido.porcentaje_participacion = round(partido.participantes * 100 / partido.total_managers) if partido.total_managers else 0
        score_match = re.search(r'\d+\s*[–-]\s*\d+', partido.resultado or '')
        partido.resultado_corto = score_match.group(0) if score_match else partido.resultado
        if can_follow_vip:
            voted_by_division = {}
            for vote in partido.votos.all():
                voted_by_division.setdefault(vote.division, {})[vote.manager] = vote
            partido.estado_divisiones = []
            for division, managers in LEAGUE_MANAGERS.items():
                division_votes = list(voted_by_division.get(division, {}).values())
                record = registros_jornada.filter(division=division).order_by('-updated_at').first()
                averages = {'local': None, 'visitante': None, 'ninguno': None}
                winner_label = ''
                calculated = bool(partido.cerrado and record and record.cerrada)
                if calculated:
                    points = {name: int(row.get('app') or 0) for name, row in (record.datos or {}).items()}
                    for position in averages:
                        values = [points[vote.manager] for vote in division_votes if vote.posicionamiento == position and vote.manager in points]
                        averages[position] = round(sum(values) / len(values), 2) if values else None
                    valid = {key: value for key, value in averages.items() if value is not None}
                    if valid:
                        best = max(valid.values())
                        leaders = [key for key, value in valid.items() if value == best]
                        if len(leaders) == 1:
                            winner = leaders[0]
                            winner_label = partido.equipo_local if winner == 'local' else partido.equipo_visitante if winner == 'visitante' else 'Ninguno de los dos'
                partido.estado_divisiones.append({
                    'division': division,
                    'votados': [voted_by_division.get(division, {}).get(manager) for manager in managers if manager in voted_by_division.get(division, {})],
                    'pendientes': [manager for manager in managers if manager not in voted_by_division.get(division, {})],
                    'total': len(managers),
                    'porcentaje': round(len(voted_by_division.get(division, {})) * 100 / len(managers)) if managers else 0,
                    'calculated': calculated,
                    'media_local': averages['local'],
                    'media_visitante': averages['visitante'],
                    'media_ninguno': averages['ninguno'],
                    'positioning_winner': winner_label,
                })
        groups = {'local': [], 'visitante': [], 'ninguno': []}
        for vote in partido.votos.all():
            if partido.puntos_jornada_disponibles and vote.posicionamiento in groups and (vote.division, vote.manager) in manager_points:
                groups[vote.posicionamiento].append(manager_points.get((vote.division, vote.manager), 0))
        partido.media_local = round(sum(groups['local']) / len(groups['local']), 2) if groups['local'] else None
        partido.media_visitante = round(sum(groups['visitante']) / len(groups['visitante']), 2) if groups['visitante'] else None
        partido.media_ninguno = round(sum(groups['ninguno']) / len(groups['ninguno']), 2) if groups['ninguno'] else None
        partido.ganador_posicionamiento = ''
        vip_averages = {'local': partido.media_local, 'visitante': partido.media_visitante, 'ninguno': partido.media_ninguno}
        valid_averages = {key: value for key, value in vip_averages.items() if value is not None}
        if valid_averages:
            best = max(valid_averages.values())
            leaders = [key for key, value in valid_averages.items() if value == best]
            partido.ganador_posicionamiento = leaders[0] if len(leaders) == 1 else ''
        partido.acertantes_goles = [v for v in partido.votos.all() if partido.cerrado and v.pronostico_goles == partido.opcion_goles_real]
        partido.penalty_deadline_open = not partido.fecha_limite_penalizaciones or timezone.now() <= partido.fecha_limite_penalizaciones
        partido.penalty_last_day = bool(partido.fecha_limite_penalizaciones and
            timedelta(0) < partido.fecha_limite_penalizaciones - timezone.now() <= timedelta(days=1))
        for winner in partido.acertantes_goles:
            if management:
                winner.penalty_emails = sorted(winner.correos_penalizacion.all(), key=lambda email: (email.creado, email.pk), reverse=True)
                winner.latest_penalty_email = winner.penalty_emails[0] if winner.penalty_emails else None
            penalties = winner.penalizaciones_objetivo or ({winner.objetivo_penalizacion: 50} if winner.objetivo_penalizacion else {})
            winner.penalty_distribution = list(penalties.items())
            winner.manual_targets = [name for name in LEAGUE_MANAGERS.get(winner.division, []) if name != winner.manager]
            winner.can_manual_penalty = is_admin or winner.division in assigned_divisions or winner.division in protected_divisions
        if management:
            from .vip_management import penalty_progress
            partido.penalty_progress = penalty_progress(partido.acertantes_goles, LEAGUE_MANAGERS)
    if not management:
        for panel in vip_statistics_panels(request, partidos):
            panel['match'].results_panel = panel
    return render(request, 'vip_matches.html', {'partidos': partidos, 'is_admin': is_admin, 'can_create_vip': can_create_vip, 'can_follow_vip': can_follow_vip, 'management': management, 'message': message, 'divisions': LEAGUE_MANAGERS.keys(), 'emergency_code_info': emergency_code_info, 'brevo_tracking_ready': bool(settings.BREVO_WEBHOOK_TOKEN)})


def vip_penalty_choice(request, token):
    from .cup import cup_awards
    copa_awards = cup_awards(2026)
    message = ''
    try:
        identity = signing.loads(token, salt='vip-penalty', max_age=60 * 60 * 24 * 14)
    except (signing.BadSignature, signing.SignatureExpired):
        return render(request, 'vip_penalty_choice.html', {'invalid': True})
    partido = get_object_or_404(PartidoVIP, pk=identity.get('partido'), cerrado=True)
    division = identity.get('division', '')
    manager = identity.get('manager', '')
    if division == 'Segunda División' and manager.replace(' ', '').casefold() == 'emcasa':
        manager = 'Donatelo'
    vote = get_object_or_404(VotoPartidoVIP, partido=partido, division=division, manager=manager, pronostico_goles=partido.opcion_goles_real)
    standings = {name: 0 for name in LEAGUE_MANAGERS.get(division, [])}
    seen_journeys = set()
    records = []
    for record in JornadaRegistro.objects.filter(division=division).order_by('jornada', '-updated_at'):
        if record.jornada not in seen_journeys:
            records.append(record)
            seen_journeys.add(record.jornada)
    for record in records:
        vip_adjustments = vip_adjustments_for_journey(record.jornada)
        for name, values in (record.datos or {}).items():
            app = int(values.get('app') or 0)
            quinielas = int(values.get('q') or 0)
            porras = int(values.get('p') or 0)
            penalty = int(values.get('penalty') or 0)
            standings[name] = standings.get(name, 0) + app + quinielas * 5 + porras * 10 - penalty + vip_adjustments.get((division, name), 0) + copa_awards.get((record.jornada, division, name), 0)
    general_standings = [
        {'position': position, 'manager': name, 'points': points}
        for position, (name, points) in enumerate(sorted(standings.items(), key=lambda item: (-item[1], item[0].casefold())), start=1)
    ]
    managers = [name for name in LEAGUE_MANAGERS.get(division, []) if name != manager]
    received = {name: 0 for name in managers}
    for other_vote in VotoPartidoVIP.objects.filter(partido=partido, division=division):
        penalties = other_vote.penalizaciones_objetivo or ({other_vote.objetivo_penalizacion: 50} if other_vote.objetivo_penalizacion else {})
        for target, points in penalties.items():
            received[target] = received.get(target, 0) + int(points or 0)
    deadline_expired = bool(partido.fecha_limite_penalizaciones and timezone.now() > partido.fecha_limite_penalizaciones)
    if request.method == 'POST' and deadline_expired:
        message = 'El plazo para repartir puntos ya ha finalizado.'
    elif request.method == 'POST' and not vote.penalizaciones_objetivo and not vote.objetivo_penalizacion:
        allocations = {}
        invalid_amount = False
        for index, target in enumerate(managers):
            raw = request.POST.get(f'points_{index}', '0').strip() or '0'
            try:
                points = int(raw)
            except ValueError:
                invalid_amount = True
                break
            if points < 0 or points > 50:
                invalid_amount = True
                break
            if points:
                allocations[target] = points
        total = sum(allocations.values())
        if invalid_amount or total != 50:
            message = 'El reparto debe sumar exactamente 50 puntos antes de confirmarlo.'
        elif any(received.get(target, 0) + points > 150 for target, points in allocations.items()):
            message = 'Ese reparto no está disponible. Redistribuye los 50 puntos entre otros managers.'
        else:
            with transaction.atomic():
                locked_vote = VotoPartidoVIP.objects.select_for_update().get(pk=vote.pk)
                if locked_vote.penalizaciones_objetivo or locked_vote.objetivo_penalizacion:
                    message = 'Este reparto ya estaba registrado y no puede modificarse.'
                else:
                    locked_vote.penalizaciones_objetivo = allocations
                    locked_vote.save(update_fields=['penalizaciones_objetivo', 'actualizado'])
                    vote = locked_vote
                    message = f'Reparto guardado correctamente: {total} puntos en total.'
    available = [{'name': name, 'received': received.get(name, 0), 'remaining': max(0, 150 - received.get(name, 0))} for name in managers]
    saved_penalties = vote.penalizaciones_objetivo or ({vote.objetivo_penalizacion: 50} if vote.objetivo_penalizacion else {})
    return render(request, 'vip_penalty_choice.html', {'partido': partido, 'division': division, 'manager': manager, 'vote': vote, 'available': available, 'saved_penalties': saved_penalties, 'general_standings': general_standings, 'message': message, 'invalid': False, 'deadline_expired': deadline_expired})


def vip_vote(request, partido_id):
    partido = get_object_or_404(PartidoVIP, pk=partido_id)
    voting_closed = partido.cerrado or timezone.now() > partido.fecha_cierre
    position_votes = {'local': [], 'visitante': [], 'ninguno': []}
    for previous_vote in partido.votos.order_by('division', 'manager'):
        position_votes.setdefault(previous_vote.posicionamiento, []).append({'manager': previous_vote.manager, 'division': previous_vote.division})
    logo_fields = []
    preferred_local = get_preferred_team_logo(partido.equipo_local)
    preferred_visitante = get_preferred_team_logo(partido.equipo_visitante)
    if not partido.escudo_local:
        partido.escudo_local = preferred_local or get_team_logo(partido.equipo_local)
        logo_fields.append('escudo_local')
    if not partido.escudo_visitante:
        partido.escudo_visitante = preferred_visitante or get_team_logo(partido.equipo_visitante)
        logo_fields.append('escudo_visitante')
    if logo_fields and (partido.escudo_local or partido.escudo_visitante):
        partido.save(update_fields=logo_fields)
    message = ''
    selected_division = request.POST.get('division', '')
    verification_sent = False
    selected_manager = request.POST.get('manager', '')
    existing_vote = None
    if request.method == 'POST' and not voting_closed:
        action = request.POST.get('action')
        contact = ContactoManager.objects.filter(division=selected_division, manager=selected_manager).first()
        if selected_division and selected_manager:
            existing_vote = VotoPartidoVIP.objects.filter(partido=partido, division=selected_division, manager=selected_manager).first()
        if action == 'show_vote':
            verification_sent = True
            message = 'Introduce el código que recibiste para confirmar tu voto.'
        elif action == 'send_code' and contact and contact.email.lower() == request.POST.get('email', '').strip().lower():
            if existing_vote:
                message = 'Este manager ya ha votado. Cada manager solo puede votar una vez.'
                return render(request, 'vip_vote.html', {'partido': partido, 'league_managers': LEAGUE_MANAGERS, 'selected_division': selected_division, 'selected_manager': selected_manager, 'verification_sent': False, 'message': message, 'existing_vote': existing_vote, 'position_votes': position_votes, 'voting_closed': voting_closed})
            code = f'{secrets.randbelow(1000000):06d}'
            try:
                sent_count = EmailMessage(subject=f'Código de votación — {partido.titulo}', body=f'Tu código para votar es {code}. Caduca en 15 minutos.', to=[contact.email]).send(fail_silently=False)
            except Exception:
                logger.exception('No se pudo enviar el código VIP a %s (%s)', selected_manager, selected_division)
                sent_count = 0
            if sent_count:
                request.session[f'vip_code_{partido.id}'] = {'division': selected_division, 'manager': selected_manager, 'code': code, 'expires': (timezone.now() + timedelta(minutes=15)).isoformat()}
                verification_sent = True
                message = 'Código enviado correctamente. Revisa tu correo, el spam y la carpeta de promociones.'
            else:
                message = 'No se ha podido enviar el código. Inténtalo de nuevo dentro de unos segundos o avisa al administrador.'
        elif action == 'send_code':
            message = 'El correo no coincide con el registrado para ese manager.'
        elif action == 'vote':
            verification = request.session.get(f'vip_code_{partido.id}', {})
            submitted_code = request.POST.get('code', '').strip()
            valid = verification.get('division') == selected_division and verification.get('manager') == selected_manager and verification.get('code') == submitted_code and verification.get('expires', '') > timezone.now().isoformat()
            emergency_record = None
            if not valid:
                candidates = CodigoEmergenciaVIP.objects.filter(
                    partido=partido,
                    division=selected_division,
                    manager=selected_manager,
                    proposito='votar',
                    usado__isnull=True,
                    caduca__gt=timezone.now(),
                )
                emergency_record = next((item for item in candidates if check_password(submitted_code, item.codigo_hash)), None)
                valid = emergency_record is not None
            if not valid:
                message = 'El código no es correcto o ha caducado. Solicita uno nuevo.'
                verification_sent = True
            elif selected_manager in LEAGUE_MANAGERS.get(selected_division, []):
                if existing_vote:
                    message = 'Este manager ya había votado. Cada manager solo puede votar una vez.'
                    verification_sent = True
                    return render(request, 'vip_vote.html', {'partido': partido, 'league_managers': LEAGUE_MANAGERS, 'selected_division': selected_division, 'selected_manager': selected_manager, 'verification_sent': verification_sent, 'message': message, 'existing_vote': existing_vote, 'position_votes': position_votes, 'voting_closed': voting_closed})
                existing_vote = VotoPartidoVIP.objects.create(partido=partido, division=selected_division, manager=selected_manager, posicionamiento=request.POST.get('posicionamiento'), pronostico_goles=request.POST.get('pronostico_goles'), origen='usuario')
                created = True
                if emergency_record:
                    emergency_record.usado = timezone.now()
                    emergency_record.save(update_fields=['usado'])
                contact = ContactoManager.objects.filter(division=selected_division, manager=selected_manager).first()
                if contact and contact.email:
                    EmailMessage(subject=f'Voto confirmado — {partido.titulo}', body=f'Hola {selected_manager}. Tu voto para {partido.titulo} ha quedado registrado correctamente.', to=[contact.email]).send(fail_silently=True)
                request.session.pop(f'vip_code_{partido.id}', None)
                message = ('Voto guardado correctamente.' if created else 'Tu voto anterior se ha actualizado correctamente.') + ' Te hemos enviado una confirmación si tenemos tu correo.'
    return render(request, 'vip_vote.html', {'partido': partido, 'league_managers': LEAGUE_MANAGERS, 'selected_division': selected_division, 'selected_manager': selected_manager, 'verification_sent': verification_sent, 'message': message, 'existing_vote': existing_vote, 'position_votes': position_votes, 'voting_closed': voting_closed})


@login_required
def origins(request):
    coordinates = {
        'a coruna': (43.36, -8.41), 'alava': (42.85, -2.67), 'albacete': (38.99, -1.86), 'alicante': (38.35, -0.49), 'almeria': (36.84, -2.46), 'asturias': (43.36, -5.85), 'avila': (40.66, -4.70),
        'badajoz': (38.88, -6.97), 'barcelona': (41.39, 2.17), 'bizkaia': (43.26, -2.93), 'burgos': (42.34, -3.70), 'caceres': (39.48, -6.37), 'cadiz': (36.53, -6.29), 'cantabria': (43.46, -3.81),
        'castellon': (39.99, -0.04), 'ceuta': (35.89, -5.32), 'ciudad real': (38.99, -3.93), 'cordoba': (37.89, -4.78), 'cuenca': (40.07, -2.14), 'girona': (41.98, 2.82), 'granada': (37.18, -3.60),
        'guadalajara': (40.63, -3.17), 'gipuzkoa': (43.32, -1.98), 'guipuzcoa': (43.32, -1.98), 'huelva': (37.26, -6.94), 'huesca': (42.14, -0.41), 'illes balears': (39.57, 2.65), 'islas baleares': (39.57, 2.65),
        'jaen': (37.78, -3.79), 'la rioja': (42.47, -2.45), 'las palmas': (28.12, -15.44), 'leon': (42.60, -5.57), 'lleida': (41.62, 0.62), 'lugo': (43.01, -7.56), 'madrid': (40.42, -3.70),
        'malaga': (36.72, -4.42), 'melilla': (35.29, -2.94), 'murcia': (37.98, -1.13), 'navarra': (42.82, -1.64), 'ourense': (42.34, -7.86), 'palencia': (42.01, -4.53), 'pontevedra': (42.43, -8.64),
        'salamanca': (40.97, -5.66), 'santa cruz de tenerife': (28.46, -16.25), 'segovia': (40.95, -4.12), 'sevilla': (37.39, -5.98), 'soria': (41.76, -2.47), 'tarragona': (41.12, 1.25), 'teruel': (40.34, -1.11),
        'toledo': (39.86, -4.03), 'valencia': (39.47, -0.38), 'valladolid': (41.65, -4.72), 'zamora': (41.50, -5.74), 'zaragoza': (41.65, -0.89),
    }
    grouped, unresolved = {}, []
    aliases = {'coruna': 'a coruna', 'vizcaya': 'bizkaia', 'baleares': 'islas baleares'}
    for contact in ContactoManager.objects.exclude(provincia='').order_by('provincia', 'manager'):
        key = ''.join(character for character in unicodedata.normalize('NFD', contact.provincia.lower().strip()) if unicodedata.category(character) != 'Mn')
        key = aliases.get(key, key)
        point = coordinates.get(key)
        if not point:
            unresolved.append({'manager': contact.manager, 'provincia': contact.provincia, 'division': contact.division})
            continue
        item = grouped.setdefault(key, {'provincia': contact.provincia, 'lat': point[0], 'lon': point[1], 'managers': []})
        item['managers'].append({'manager': contact.manager, 'division': contact.division})
    return render(request, 'origins.html', {'markers': list(grouped.values()), 'unresolved': unresolved, 'total': ContactoManager.objects.exclude(provincia='').count()})


@login_required
def tournaments(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    divisions = ['Primera Divisi\u00f3n', 'Segunda Divisi\u00f3n', 'Primera RFEF', 'Segunda RFEF', 'Liga Moeve']
    return render(request, 'tournaments.html', {'divisions': divisions})


@login_required
def statistics(request):
    divisions = ['Primera División', 'Segunda División', 'Primera RFEF', 'Segunda RFEF', 'Liga Moeve']
    return render(request, 'statistics.html', {'divisions': divisions, 'jornadas': ordered_journeys(),
        'selected_division': request.GET.get('division', '')})


@login_required
def league_playoffs(request):
    from .playoffs import playoff_data
    divisions = [
        'Primera División', 'Segunda División', 'Primera RFEF', 'Segunda RFEF', 'Liga Moeve',
    ]
    division = request.GET.get('division', divisions[0])
    if division not in divisions:
        division = divisions[0]
    return render(request, 'league_playoffs.html', {'divisions': divisions, 'division': division,
                                                  'playoffs': playoff_data(2026, division)})


def vip_statistics_panels(request, partidos, notify_winners=False):
    panels = []
    roster = active_league_managers()
    for partido in partidos:
        divisions = []
        all_votes = list(partido.votos.all())
        show_position_managers = partido.cerrado or timezone.now() >= partido.fecha_cierre
        for division, managers in LEAGUE_MANAGERS.items():
            votes = [vote for vote in all_votes if vote.division == division]
            division_total = len(set(roster.get(division, [])) | {vote.manager for vote in votes})
            record = JornadaRegistro.objects.filter(jornada=partido.jornada, division=division).order_by('-updated_at').first() if partido.jornada else None
            media_local = media_visitante = media_ninguno = None
            positioning_winner = ''
            if partido.cerrado and record and record.cerrada:
                manager_points = {name: int(row.get('app') or 0) for name, row in (record.datos or {}).items()}
                local_points = [manager_points[vote.manager] for vote in votes if vote.posicionamiento == 'local' and vote.manager in manager_points]
                visitor_points = [manager_points[vote.manager] for vote in votes if vote.posicionamiento == 'visitante' and vote.manager in manager_points]
                neither_points = [manager_points[vote.manager] for vote in votes if vote.posicionamiento == 'ninguno' and vote.manager in manager_points]
                media_local = round(sum(local_points) / len(local_points), 2) if local_points else None
                media_visitante = round(sum(visitor_points) / len(visitor_points), 2) if visitor_points else None
                media_ninguno = round(sum(neither_points) / len(neither_points), 2) if neither_points else None
                averages = {'local': media_local, 'visitante': media_visitante, 'ninguno': media_ninguno}
                valid_averages = {key: value for key, value in averages.items() if value is not None}
                if valid_averages:
                    best = max(valid_averages.values())
                    leaders = [key for key, value in valid_averages.items() if value == best]
                    winner_position = leaders[0] if len(leaders) == 1 else ''
                else:
                    winner_position = ''
                if winner_position:
                    positioning_winner = partido.equipo_local if winner_position == 'local' else partido.equipo_visitante if winner_position == 'visitante' else 'Ninguno de los dos'
                    if notify_winners:
                        send_vip_position_winner_emails(request, partido, division, winner_position, votes)
            total = len(votes)
            positions = {key: sum(v.posicionamiento == key for v in votes) for key in ('local', 'visitante', 'ninguno')}
            goals = {key: sum(v.pronostico_goles == key for v in votes) for key in ('0', '1', '2', '3+')}
            targets = {}
            penalty_actions = []
            for vote in votes:
                penalties = vote.penalizaciones_objetivo or ({vote.objetivo_penalizacion: 50} if vote.objetivo_penalizacion else {})
                for target, points in penalties.items():
                    targets[target] = targets.get(target, 0) + int(points or 0)
                if vote.pronostico_goles == partido.opcion_goles_real:
                    penalty_actions.append({'manager': vote.manager, 'executed': bool(penalties), 'allocations': sorted(penalties.items())})
            divisions.append({
                'name': division,
                'votes': total,
                'total': division_total,
                'percentage': round(total * 100 / division_total) if division_total else 0,
                'calculated': bool(partido.cerrado and record and record.cerrada),
                'media_local': media_local,
                'media_visitante': media_visitante,
                'media_ninguno': media_ninguno,
                'positioning_winner': positioning_winner,
                'positions': positions,
                'position_managers': {
                    key: sorted((vote.manager for vote in votes if vote.posicionamiento == key), key=str.casefold)
                    if show_position_managers else []
                    for key in ('local', 'visitante', 'ninguno')
                },
                'goals': [
                    {'label': '0 goles', 'count': goals['0']},
                    {'label': '1 gol', 'count': goals['1']},
                    {'label': '2 goles', 'count': goals['2']},
                    {'label': '3 o más', 'count': goals['3+']},
                ],
                'targets': sorted(targets.items(), key=lambda item: (-item[1], item[0])),
                'penalty_actions': penalty_actions,
            })
        panels.append({'match': partido, 'divisions': divisions, 'show_position_managers': show_position_managers})
    return panels


@login_required
def vip_statistics(request):
    partidos = PartidoVIP.objects.prefetch_related('votos').order_by('-creado')
    return render(request, 'vip_statistics.html', {'panels': vip_statistics_panels(request, partidos, notify_winners=True)})


@login_required
def statistics_api(request, season, jornada):
    try:
        through = int(request.GET.get('through', '0'))
    except ValueError:
        through = 0
    return JsonResponse(statistics_data(season, jornada, request.GET.get('division', ''),
        request.GET.get('mode', 'round'), through))


def statistics_data(season, jornada, division, mode='round', through=0):
    """Shared calculation for the web standings and the division's email image."""
    from .cup import cup_awards
    copa_awards = cup_awards(season)
    # 123 was briefly offered as a separate 23AP in error; preserve any saved
    # record for recovery but never include it in league totals.
    queryset = JornadaRegistro.objects.filter(season=season, division=division).exclude(jornada=123)
    if mode != 'general':
        queryset = queryset.filter(jornada=jornada)
    else:
        if through > 0:
            postponed = included_through(through)
            queryset = queryset.filter(Q(jornada__lte=through) | Q(jornada__in=postponed))
    records, seen = [], set()
    for record in queryset.order_by('jornada', '-updated_at'):
        if record.jornada not in seen:
            records.append(record)
            seen.add(record.jornada)
    totals, clause_links = {}, {}
    for record in records:
        vip_adjustments = vip_adjustments_for_journey(record.jornada)
        for manager, values in record.datos.items():
            row = totals.setdefault(manager, {'manager': manager, 'app': 0, 'quinielas': 0, 'porras': 0, 'bonus': 0, 'money': 0, 'penalty': 0, 'vip': 0, 'cup': 0, 'total': 0})
            app = int(values.get('app') or 0)
            quinielas = int(values.get('q') or 0)
            porras = int(values.get('p') or 0)
            bonus = quinielas * 5 + porras * 10
            penalty = int(values.get('penalty') or 0)
            money = int(''.join(character for character in str(values.get('money') or '') if character.isdigit()) or 0)
            row['app'] += app
            row['quinielas'] += quinielas
            row['porras'] += porras
            row['bonus'] += bonus
            row['money'] += money
            row['penalty'] += penalty
            vip = vip_adjustments.get((record.division, manager), 0)
            row['vip'] += vip
            cup = copa_awards.get((record.jornada, record.division, manager), 0)
            row['cup'] += cup
            row['total'] += app + bonus - penalty + vip + cup
            for clause in values.get('clauses', []):
                if not isinstance(clause, dict):
                    continue
                target = clause.get('to', '').strip()
                value = int(clause.get('value') or 0)
                if target and value:
                    link = clause_links.setdefault((manager, target), {'source': manager, 'target': target, 'count': 0, 'value': 0})
                    link['count'] += 1
                    link['value'] += value
    rows = list(totals.values())
    cutoff_closed = any(record.jornada == through and record.cerrada for record in records) if through else False
    return {'rows': rows, 'clause_network': list(clause_links.values()), 'closed': bool(records and all(record.cerrada for record in records)), 'journeys': len(records), 'cutoff_closed': cutoff_closed}


class AppLoginView(LoginView):
    authentication_form = LoginForm
    template_name = 'login.html'

    def form_valid(self, form):
        account = UserAccess.objects.filter(user=form.get_user()).first()
        if account and account.access_expires_at and account.access_expires_at <= timezone.now():
            form.add_error(None, 'Tu acceso ha caducado. No es un problema de contraseña. Contacta con el administrador de la liga para renovar el acceso; no necesitas enviar tu contraseña.')
            return self.form_invalid(form)
        return super().form_valid(form)

    def get_success_url(self):
        access, _ = UserAccess.objects.get_or_create(user=self.request.user)
        return '/cambiar-contrasena/' if access.must_change_password else '/'


@login_required
def change_password(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    if request.method == 'POST':
        form = FirstPasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            form.save()
            access.must_change_password = False
            access.password_changed_at = timezone.now()
            access.save(update_fields=['must_change_password', 'password_changed_at'])
            return redirect('/')
    else:
        form = FirstPasswordChangeForm(request.user)
    return render(request, 'change_password.html', {'form': form})


@login_required
def _legacy_setup_collaborators(request):
    if request.user.username.casefold() != 'atleti69':
        return redirect('/')
    names = ['Kabes Team', 'LLull Team', 'Reventao', 'Carbayon']
    message = ''
    if request.method == 'POST' and request.POST.get('action') == 'create_user':
        username = request.POST.get('new_username', '').strip()
        password = request.POST.get('new_password', '')
        duration = max(1, int(request.POST.get('duration', '1') or 1))
        unit = request.POST.get('duration_unit', 'permanent')
        if username and password:
            user, _ = get_user_model().objects.get_or_create(username=username)
            user.set_password(password)
            user.save()
            expires_at = None
            if unit == 'hours':
                expires_at = timezone.now() + timedelta(hours=duration)
            elif unit == 'days':
                expires_at = timezone.now() + timedelta(days=duration)
            UserAccess.objects.update_or_create(
                user=user,
                defaults={
                    'must_change_password': True,
                    'is_viewer': True,
                    'access_expires_at': expires_at,
                },
            )
            message = f'Usuario {username} creado correctamente.'
        else:
            message = 'Es necesario indicar usuario y contraseña.'
    elif request.method == 'POST':
        for username in names:
            password = request.POST.get('password_' + username, '')
            if password:
                user, _ = get_user_model().objects.get_or_create(username=username)
                user.set_password(password)
                user.save(update_fields=['password'])
                UserAccess.objects.update_or_create(user=user, defaults={'must_change_password': True})
        message = 'Cuentas guardadas correctamente. Cada colaborador deberá cambiar su contraseña al entrar.'
    managed_users = UserAccess.objects.select_related('user').order_by('role', 'user__username')
    recent_changes = CambioRegistro.objects.select_related('usuario').order_by('-creado')[:100]
    return render(request, 'setup_collaborators.html', {
        'names': names,
        'message': message,
        'managed_users': managed_users,
        'recent_changes': recent_changes,
    })


@login_required
def setup_collaborators(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if request.user.username.casefold() != 'atleti69':
        return redirect('/')
    restore_all_fixed_staff_access()
    divisions = ['Primera División', 'Segunda División', 'Primera RFEF', 'Segunda RFEF', 'Liga Moeve']
    message = ''
    if request.method == 'POST':
        action = request.POST.get('action', '')
        target_id = request.POST.get('user_id')
        if action == 'delete_user' and target_id:
            target = get_user_model().objects.filter(pk=target_id).first()
            if target and target.username.casefold() not in {username.casefold() for username in EDIT_DIVISIONS}:
                target_access, _ = UserAccess.objects.get_or_create(user=target)
                target_access.role = 'viewer'
                target_access.is_viewer = True
                target_access.editable_divisions = []
                target_access.save(update_fields=['role', 'is_viewer', 'editable_divisions'])
                CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='eliminar administrador', detalle={'usuario': target.username})
                message = f'{target.username} ya no es administrador. Su cuenta se conserva como solo consulta.'
        elif action == 'reset_password' and target_id:
            target = get_user_model().objects.filter(pk=target_id).first()
            new_password = request.POST.get('new_password', '')
            if target and new_password:
                target.set_password(new_password)
                target.save(update_fields=['password'])
                target_access, _ = UserAccess.objects.get_or_create(user=target)
                target_access.must_change_password = target != request.user
                target_access.save(update_fields=['must_change_password'])
                CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='cambiar contrase\u00f1a', detalle={'usuario': target.username})
                message = f'Contrase\u00f1a de {target.username} actualizada.'
        elif action == 'update_user' and target_id:
            target = get_user_model().objects.filter(pk=target_id).first()
            if target and target.username.casefold() != 'atleti69':
                target_access, _ = UserAccess.objects.get_or_create(user=target)
                selected_divisions = request.POST.getlist('divisions')
                if selected_divisions:
                    target_access.role = 'collaborator'
                    target_access.is_viewer = False
                    target_access.editable_divisions = selected_divisions
                    target_access.save(update_fields=['role', 'is_viewer', 'editable_divisions'])
                    CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='cambiar divisiones de administrador', detalle={'usuario': target.username, 'divisiones': selected_divisions})
                    message = f'Divisiones de {target.username} actualizadas.'
                else:
                    message = 'Selecciona al menos una división para ese administrador.'
        elif action == 'create_user':
            username = request.POST.get('new_username', '').strip()
            password = request.POST.get('new_password', '')
            selected_divisions = request.POST.getlist('divisions')
            if username and password and selected_divisions:
                user, _ = get_user_model().objects.get_or_create(username=username)
                user.set_password(password)
                user.save()
                UserAccess.objects.update_or_create(user=user, defaults={
                    'must_change_password': True,
                    'is_viewer': False,
                    'role': 'collaborator',
                    'editable_divisions': selected_divisions,
                    'access_expires_at': None,
                })
                CambioRegistro.objects.create(usuario=request.user, jornada=0, accion='crear administrador de división', detalle={'usuario': username, 'divisiones': selected_divisions})
                message = f'Administrador {username} creado correctamente.'
            else:
                message = 'Indica usuario, contraseña y al menos una división.'
    managed_users = UserAccess.objects.select_related('user').filter(role__in=['admin', 'collaborator']).order_by('user__username')
    return render(request, 'setup_collaborators.html', {'message': message, 'managed_users': managed_users, 'divisions': divisions})


@login_required
def administration_log(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if request.user.username.casefold() != 'atleti69':
        return redirect('/')
    recent_changes = CambioRegistro.objects.select_related('usuario').order_by('-creado')[:500]
    return render(request, 'administration_log.html', {'recent_changes': recent_changes})


@login_required
def dashboard(request):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    if access.access_expires_at and access.access_expires_at <= timezone.now():
        logout(request)
        return redirect('/login/?expired=1')
    if access.must_change_password:
        return redirect('/cambiar-contrasena/')
    if access.role == 'viewer':
        return redirect('/')
    divisions = [('Primera División', 'Kabes Team'), ('Segunda División', 'LLull Team'), ('Primera RFEF', 'Reventao'), ('Segunda RFEF', 'Pablo Cuevas'), ('Liga Moeve', 'Kabes Team')]
    users = active_league_managers()
    legacy_allowed = fixed_edit_divisions(request.user.username)
    editable_divisions = [division for division, _ in divisions if division in legacy_allowed]
    editable_divisions.extend(access.editable_divisions)
    return render(request, 'dashboard.html', {
        'divisions': divisions,
        'users': users,
        'initial_users': next(iter(users.values())),
        'jornadas': ordered_journeys(),
        'editable_divisions': list(dict.fromkeys(editable_divisions)),
        'can_edit_all': request.user.username.casefold() == 'atleti69' or access.role == 'admin',
    })


@login_required
def matches_api(request, season, round_number):
    try:
        return JsonResponse({'matches': get_matches(season, round_number)})
    except Exception as exc:
        return JsonResponse({'error': 'No se pudieron actualizar los partidos', 'detail': str(exc)}, status=502)


@csrf_exempt
@login_required
@transaction.atomic
def jornada_api(request, season, jornada):
    access, _ = UserAccess.objects.get_or_create(user=request.user)
    access = restore_fixed_staff_access(request.user, access)
    import json
    division = request.GET.get('division', '')
    if request.method == 'POST':
        try:
            division = json.loads(request.body or '{}').get('division', division)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Datos no válidos'}, status=400)
    if request.method == 'GET':
        has_vip, vip_positioning, vip_penalties = vip_breakdown_for_journey(jornada, division)
        from .cup import cup_awards
        prizes = {manager: points for (award_journey, award_division, manager), points in cup_awards(season).items() if award_journey == jornada and award_division == division}
        cup_data = {'has_cup': jornada in (13, 15, 17, 19, 36) and CopaReySorteo.objects.filter(season=season).exists(), 'cup_prizes': prizes}
        registro = JornadaRegistro.objects.filter(season=season, jornada=jornada, division=division).order_by('-updated_at').first()
        if not registro:
            return JsonResponse({'datos': {}, 'cerrada': False, 'has_vip': has_vip, 'vip_positioning': vip_positioning, 'vip_penalties': vip_penalties, **cup_data})
        return JsonResponse({'datos': registro.datos, 'cerrada': registro.cerrada, 'has_vip': has_vip, 'vip_positioning': vip_positioning, 'vip_penalties': vip_penalties, **cup_data})
    if request.method == 'POST':
        allowed = fixed_edit_divisions(request.user.username)
        can_edit = access.role == 'admin' or '*' in allowed or division in access.editable_divisions or division in allowed
        if not can_edit:
            return JsonResponse({'error': 'Solo puedes consultar esta división'}, status=403)
        payload = json.loads(request.body or '{}')
        from .clause_data import clause_snapshot, clause_totals, merge_journey_data, normalize_clauses
        # Serialize saves from the same account and edit the record used by GET,
        # not an older account-specific copy of the jornada.
        UserAccess.objects.select_for_update().get(pk=access.pk)
        registro = JornadaRegistro.objects.select_for_update().filter(
            season=season, jornada=jornada, division=division,
        ).order_by('-updated_at', '-id').first()
        if registro is None:
            registro = JornadaRegistro.objects.create(user_access=access, season=season, jornada=jornada, division=division)
        if registro.cerrada:
            is_admin = request.user.username.casefold() == 'atleti69' or access.role == 'admin'
            is_reopening = payload.get('cerrada') is False
            if not is_admin or not is_reopening:
                return JsonResponse({'error': 'La jornada está cerrada. Debes reabrirla antes de modificarla.'}, status=403)
        was_closed = registro.cerrada
        before_clauses = clause_snapshot(registro.datos)
        clause_update = payload.get('clause_update')
        try:
            if clause_update is not None:
                if not isinstance(clause_update, dict):
                    raise ValueError('Actualización de cláusulas no válida.')
                manager = clause_update.get('manager')
                if not isinstance(manager, str) or not manager:
                    raise ValueError('Manager de jornada no válido.')
                baseline = payload.get('datos', {}).get(manager) if isinstance(payload.get('datos'), dict) else None
                if manager not in registro.datos and not isinstance(baseline, dict):
                    raise ValueError('Manager de jornada no válido.')
                items = normalize_clauses(clause_update.get('clauses'))
                data = {name: dict(row) for name, row in registro.datos.items()}
                data[manager] = {**data.get(manager, baseline or {}), 'clauses': items, **clause_totals(items)}
            else:
                data = merge_journey_data(registro.datos, payload.get('datos', {}))
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        registro.datos = data
        registro.cerrada = bool(payload.get('cerrada', registro.cerrada))
        registro.save(update_fields=['datos', 'cerrada', 'updated_at'])
        detail = {'cerrada': registro.cerrada, 'usuarios': len(registro.datos)}
        after_clauses = clause_snapshot(registro.datos)
        if before_clauses != after_clauses:
            detail.update({'clausulas_antes': before_clauses, 'clausulas_despues': after_clauses})
        CambioRegistro.objects.create(usuario=request.user, division=division, season=season, jornada=jornada,
                                      accion='editar cláusulas' if clause_update is not None else 'guardar jornada', detalle=detail)
        if registro.cerrada and not was_closed:
            from .journey_emails import send_journey_standings
            transaction.on_commit(lambda: send_journey_standings(registro.pk, request.user.pk))
            if jornada in (13, 15, 17, 19):
                from .cup import send_cup_advancement_emails
                transaction.on_commit(lambda: send_cup_advancement_emails(season, jornada, request.user.pk))
        return JsonResponse({'ok': True, 'cerrada': registro.cerrada})
    return JsonResponse({'error': 'Método no permitido'}, status=405)
