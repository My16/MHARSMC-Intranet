"""Audio/video calls through a self-hosted LiveKit server."""
import base64
import hashlib
import hmac
import json
import logging
import ssl
import time
import urllib.error
import urllib.request

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .models import BlockedUser, CallSession, Conversation, ConversationMute

RING_SECONDS = 45
EMPTY_GRACE_SECONDS = 15   # time for the caller to get into the room
log = logging.getLogger(__name__)


# ── LiveKit helpers (standard library only) ─────────────────────────────
def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def _jwt(claims, ttl):
    now = int(time.time())
    payload = {'iss': settings.LIVEKIT_API_KEY, 'nbf': now - 10, 'exp': now + ttl, **claims}
    head = _b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())
    body = _b64(json.dumps(payload).encode())
    sig = hmac.new(settings.LIVEKIT_API_SECRET.encode(), f'{head}.{body}'.encode(), hashlib.sha256)
    return f'{head}.{body}.{_b64(sig.digest())}'


def _identities_in_room(room):
    """Set of identities in the room, or None if LiveKit can't be asked."""
    token = _jwt({'video': {'roomAdmin': True, 'room': room}}, 60)
    req = urllib.request.Request(
        f'{settings.LIVEKIT_API_URL}/twirp/livekit.RoomService/ListParticipants',
        data=json.dumps({'room': room}).encode(),
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'},
    )
    try:
        context = ssl.create_default_context()
        ca_file = getattr(settings, 'LIVEKIT_CA_FILE', None)
        if ca_file:
            context.load_verify_locations(cafile=ca_file)
        with urllib.request.urlopen(req, timeout=3, context=context) as res:
            return {p['identity'] for p in json.load(res).get('participants', [])}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return set()
        log.warning('LiveKit API error %s: check LIVEKIT_API_URL, key and secret', e.code)
        return None
    except (OSError, ValueError) as e:
        log.warning('LiveKit API unreachable: %s', e)
        return None


# ── App helpers ─────────────────────────────────────────────────────────
def _name(user):
    return user.get_full_name() or user.username


def _push(user_id, data):
    async_to_sync(get_channel_layer().group_send)(
        f'notif_user_{user_id}', {'type': 'call_event', 'data': data})


def _is_blocked(conv, user):
    if conv.is_group:
        return False
    other = conv.participants.exclude(pk=user.pk).first()
    return bool(other) and (
        BlockedUser.objects.filter(blocker=user, blocked=other).exists()
        or BlockedUser.objects.filter(blocker=other, blocked=user).exists())


def _is_muted(user, conv):
    mute = ConversationMute.objects.filter(user=user, conversation=conv).first()
    return bool(mute) and mute.is_active


def _get_call(request, call_id):
    return get_object_or_404(
        CallSession, pk=call_id, conversation__participants=request.user)


def _end(call, text=None):
    """End the call once, tell everyone, and log it in the chat."""
    if not CallSession.objects.filter(pk=call.pk, ended_at__isnull=True).update(ended_at=timezone.now()):
        return
    conv = call.conversation
    for user in conv.participants.all():
        _push(user.pk, {'type': 'call_ended', 'call_id': call.pk, 'conv_id': conv.pk})
    seconds = int((timezone.now() - call.started_at).total_seconds())
    from .views import _send_group_system_message
    _send_group_system_message(
        conv, text or f'📞 Call ended · {seconds // 60}m {seconds % 60:02d}s')


def _live_call(conv):
    """The conversation's running call. Closes stale ones."""
    call = CallSession.objects.filter(conversation=conv, ended_at__isnull=True).last()
    if not call:
        return None
    age = (timezone.now() - call.started_at).total_seconds()
    if age > EMPTY_GRACE_SECONDS and _identities_in_room(call.room) == set():
        _end(call)
        return None
    return call


# ── Views ───────────────────────────────────────────────────────────────
@login_required
@require_POST
def call_start(request, conv_id):
    conv = get_object_or_404(Conversation, pk=conv_id, participants=request.user)
    if _is_blocked(conv, request.user):
        return JsonResponse({'success': False, 'error': 'You cannot call this user.'}, status=403)

    with transaction.atomic():
        Conversation.objects.select_for_update().get(pk=conv.pk)
        call = _live_call(conv)
        created = call is None
        if created:
            call = CallSession.objects.create(conversation=conv, started_by=request.user)

    if created:
        from .views import _send_group_system_message
        _send_group_system_message(conv, f'📞 {_name(request.user)} started a call')
        for user in conv.participants.exclude(pk=request.user.pk):
            if not _is_muted(user, conv):
                _push(user.pk, {
                    'type': 'call_ring', 'call_id': call.pk, 'conv_id': conv.pk,
                    'caller': _name(request.user), 'is_group': conv.is_group,
                    'title': conv.name if conv.is_group else _name(request.user),
                    'url': reverse('call_window', args=[call.pk]),
                })

    return JsonResponse({'success': True, 'url': reverse('call_window', args=[call.pk])})


@login_required
@require_GET
def call_active(request, conv_id):
    conv = get_object_or_404(Conversation, pk=conv_id, participants=request.user)
    call = _live_call(conv)
    return JsonResponse({'url': reverse('call_window', args=[call.pk]) if call else None})


@login_required
def call_window(request, call_id):
    call = _get_call(request, call_id)
    conv = call.conversation
    return render(request, 'call_window.html', {
        'call': call,
        'title': conv.get_display_name(request.user),
        'config': {
            'url': settings.LIVEKIT_URL,
            'tokenUrl': reverse('call_token', args=[call.pk]),
            'leaveUrl': reverse('call_leave', args=[call.pk]),
            'isGroup': conv.is_group,
            'startMuted': conv.is_group and conv.participants.count() > 8,
            'isCaller': call.started_by_id == request.user.pk,
            'ringSeconds': RING_SECONDS,
        },
    })


@login_required
@require_POST
def call_token(request, call_id):
    call = _get_call(request, call_id)
    if call.ended_at or _is_blocked(call.conversation, request.user):
        return JsonResponse({'error': 'This call has ended.'}, status=410)
    token = _jwt({
        'sub': str(request.user.pk),
        'name': _name(request.user),
        'video': {'room': call.room, 'roomJoin': True, 'canPublish': True, 'canSubscribe': True},
    }, 600)
    # stop ringing in this user's other tabs
    _push(request.user.pk, {'type': 'call_dismiss', 'call_id': call.pk})
    return JsonResponse({'token': token})


@login_required
@require_POST
def call_decline(request, call_id):
    call = _get_call(request, call_id)
    _push(request.user.pk, {'type': 'call_dismiss', 'call_id': call.pk})
    if not call.conversation.is_group and call.started_by_id != request.user.pk:
        _end(call, f'📞 {_name(request.user)} declined the call')
    return JsonResponse({'success': True})


@login_required
@require_POST
def call_leave(request, call_id):
    call = _get_call(request, call_id)
    if not call.ended_at:
        if not call.conversation.is_group:
            _end(call)
        else:
            others = _identities_in_room(call.room)
            if others is not None and not (others - {str(request.user.pk)}):
                _end(call)
    return JsonResponse({'success': True})