"""Production-facing Shorts domain operations.

This module is the single implementation behind ``aos.api.v1.shorts``.  It
owns Shorts state and uses hardened Accounts, Social, Media, Maps, Ads,
Notifications and Moderation contracts instead of duplicating those domains.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections import defaultdict
from typing import Any

import frappe
from frappe.utils import now_datetime

from aos.api.shared.responses import ok
from aos.api.shared.rate_limit import rate_limit, rate_limit_key, request_ip
from aos.services.accounts.identity import resolve_account_reference
from aos.services.accounts.serializers import serialize_internal_identity_map
from aos.services.media.media_service import DownloadRenditionUnavailable, MediaPermissionError, MediaService, MediaStorageError
from aos.services.notifications.service import NotificationService
from aos.services.marketplace_discovery.ids import resolve_ad_name
from aos.services.social.repository import SocialRepository

from .classification import classify_short
from .composition_options import composition_options
from .constants import (
    CAPTION_MAX_LENGTH,
    CONTENT_MODES,
    MAX_HASHTAGS,
    MAX_PHOTOS,
    REUSE_SEGMENT,
    REUSE_SIDE_BY_SIDE,
)
from .cursor import decode_cursor, encode_cursor
from .errors import ShortsConflictError, ShortsError, ShortsNotFoundError, ShortsPermissionError
from .pagination import visible_page
from .repository import delete_once as _delete_once
from .repository import insert_once as _insert_once
from .repository import insert_short_event_once as _insert_short_event_once
from .policy import (
    can_download,
    can_reuse,
    can_view,
    filter_distributable_rows,
    filter_viewable_rows,
)
from .serializers import PUBLIC_FIELDS, serialize_owner_short, serialize_short_rows
from .validation import parse_bool, parse_json_list, parse_volume, parse_sound_trim

_HASHTAG_RE=re.compile(r"^[\w]{1,64}$",re.UNICODE)


def _user(*,required=True)->str:
    user=str(getattr(getattr(frappe,'session',None),'user','Guest') or 'Guest').strip()
    if required and user=='Guest': raise ShortsPermissionError('Authentication is required.')
    return user


def _limit(value,default=20,max_value=50)->int:
    try: n=int(value or default)
    except (TypeError,ValueError): raise ShortsError('Invalid limit.',code='SHORTS_INVALID_REQUEST')
    if n<1 or n>max_value: raise ShortsError('Invalid limit.',code='SHORTS_INVALID_REQUEST')
    return n


def _rate(scope:str,*,user:str|None=None,limit=60,ttl=60):
    response=rate_limit(rate_limit_key('shorts',scope,user or request_ip()),ttl,limit,'Too many Shorts requests. Please try again later.')
    if response: raise ShortsError(response['message'],code='RATE_LIMIT',http_status=429)


def _lock_short(short_id:str):
    rows=frappe.db.sql('SELECT name FROM `tabAOS Short` WHERE name=%s FOR UPDATE',(short_id,))
    if not rows: raise ShortsNotFoundError()
    return frappe.get_doc('AOS Short',short_id)


def _owned_short(short_id:str,user:str,*,lock=False):
    doc=_lock_short(short_id) if lock else (frappe.get_doc('AOS Short',short_id) if frappe.db.exists('AOS Short',short_id) else None)
    if not doc: raise ShortsNotFoundError()
    if str(doc.owner)!=user: raise ShortsPermissionError()
    return doc


def _check_version(doc,version):
    if version not in (None,'') and str(doc.modified or '')!=str(version).strip():
        raise ShortsConflictError('Short changed since it was loaded.',code='SHORTS_VERSION_CONFLICT',data={'version':str(doc.modified or '')})



def _normalize_caption(value)->str:
    text=str(value or '').strip()
    if len(text)>CAPTION_MAX_LENGTH: raise ShortsError('Caption is too long.',code='SHORTS_INVALID_REQUEST')
    return text


def _normalize_hashtags(value)->list[str]:
    values=parse_json_list(value,field='hashtags',max_items=MAX_HASHTAGS)
    out=[]
    for raw in values:
        tag=str(raw or '').strip().lstrip('#').casefold().replace(' ','')
        if not tag or not _HASHTAG_RE.fullmatch(tag): raise ShortsError('Invalid hashtag.',code='SHORTS_INVALID_REQUEST')
        if tag not in out: out.append(tag)
    return out


def _account_ids(value)->list[str]:
    vals=parse_json_list(value,field='mention_account_ids',max_items=20)
    out=[]
    for item in vals:
        account=str(item or '').strip().upper(); user=resolve_account_reference(account)
        if not user: raise ShortsError('Invalid mentioned account.',code='SHORTS_INVALID_REQUEST')
        if account not in out: out.append(account)
    return out


def _public_ad_names(value,user:str)->list[tuple[str,str]]:
    ids=parse_json_list(value,field='ad_ids',max_items=8); out=[]
    for public_id in ids:
        public_id=str(public_id or '').strip()
        try: name=resolve_ad_name(public_id)
        except Exception as exc: raise ShortsError('Invalid Ad.',code='SHORTS_INVALID_REQUEST') from exc
        row=frappe.db.get_value('AOS Ad',name,['status','seller','public_id'],as_dict=True)
        seller_user=frappe.db.get_value('AOS Seller',row.seller,'user') if row else None
        if not row or row.status!='Active' or seller_user!=user: raise ShortsPermissionError('Ad is not eligible for this Short.')
        out.append((str(name),str(row.public_id)))
    return out


def _validate_sound(sound_id)->str|None:
    sid=str(sound_id or '').strip().upper()
    if not sid: return None
    row=frappe.db.get_value('AOS Sound',sid,['status','reuse_allowed','available_from','available_until'],as_dict=True)
    now=now_datetime()
    if not row or row.status!='active' or not int(row.reuse_allowed or 0): raise ShortsError('Sound is unavailable.',code='SHORTS_INVALID_REQUEST')
    if row.available_from and row.available_from>now: raise ShortsError('Sound is unavailable.',code='SHORTS_INVALID_REQUEST')
    if row.available_until and row.available_until<=now: raise ShortsError('Sound is unavailable.',code='SHORTS_INVALID_REQUEST')
    return sid


def _replace_hashtags(short_id:str,tags:list[str]):
    existing={r.hashtag:r.name for r in frappe.get_all('AOS Short Hashtag',filters={'short':short_id},fields=['name','hashtag'])}
    for tag,name in existing.items():
        if tag not in tags: frappe.delete_doc('AOS Short Hashtag',name,ignore_permissions=True)
    for tag in tags:
        if tag not in existing: frappe.get_doc({'doctype':'AOS Short Hashtag','short':short_id,'hashtag':tag}).insert(ignore_permissions=True)


def _replace_mentions(short_id:str,accounts:list[str],actor:str,*,comment_id=None,source_type='caption'):
    filters={'short':short_id,'source_type':source_type}
    if comment_id: filters['comment']=comment_id
    existing={r.mentioned_account:r.name for r in frappe.get_all('AOS Short Mention',filters=filters,fields=['name','mentioned_account'])}
    for account,name in existing.items():
        if account not in accounts: frappe.delete_doc('AOS Short Mention',name,ignore_permissions=True)
    for account in accounts:
        if account in existing: continue
        row=frappe.get_doc({'doctype':'AOS Short Mention','short':short_id,'comment':comment_id,'mentioned_account':account,'mentioned_by':actor,'source_type':source_type,'token':account})
        row.insert(ignore_permissions=True)

def _replace_ads(short_id:str,ads:list[tuple[str,str]]):
    names=[name for name,_ in ads]
    existing={r.ad:r.name for r in frappe.get_all('AOS Short Ad',filters={'short':short_id},fields=['name','ad'])}
    for name,rowname in existing.items():
        if name not in names: frappe.delete_doc('AOS Short Ad',rowname,ignore_permissions=True)
    for pos,name in enumerate(names):
        if name in existing: frappe.db.set_value('AOS Short Ad',existing[name],'position',pos,update_modified=False)
        else: frappe.get_doc({'doctype':'AOS Short Ad','short':short_id,'ad':name,'position':pos}).insert(ignore_permissions=True)


def _validate_selected_trim(sound_id: str | None, trim: tuple[int, int] | None) -> tuple[int, int] | None:
    if trim is None:
        return None
    if not sound_id:
        raise ShortsError('Sound trimming requires a selected sound.')
    _validate_sound(sound_id)
    start, end = trim
    if (start, end) == (0, 0):
        return (0, 0)
    seconds = frappe.db.get_value('AOS Sound', sound_id, 'duration_seconds')
    try:
        available = float(seconds)
        if not math.isfinite(available) or available <= 0 or end > math.floor(available * 1000 + 1e-7):
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise ShortsError('Sound trim exceeds the available Sound duration.', data={'field': 'sound_end_ms'}) from exc
    return start, end - start


def _replace_sound(short_id: str, sound_id: str | None, *, volume: float | None = None,
                   timing: tuple[int, int] | None = None):
    existing = frappe.db.get_value('AOS Short Sound', {'short': short_id},
                                   ['name', 'sound', 'is_original_audio'], as_dict=True)
    if existing and str(existing.sound) == str(sound_id or '') and not int(existing.is_original_audio or 0):
        updates = {}
        if volume is not None:
            updates['volume'] = volume
        if timing is not None:
            updates['start_ms'], updates['duration_ms'] = timing
        if updates:
            frappe.db.set_value('AOS Short Sound', existing.name, updates)
        return
    if existing:
        frappe.delete_doc('AOS Short Sound', existing.name, ignore_permissions=True)
    if sound_id:
        frappe.get_doc({'doctype': 'AOS Short Sound', 'short': short_id, 'sound': sound_id,
                        'start_ms': timing[0] if timing else 0, 'duration_ms': timing[1] if timing else 0,
                        'volume': volume if volume is not None else 1.0,
                        'is_original_audio': 0}).insert(ignore_permissions=True)


def _requested_audio_volumes(kwargs, content_type):
    fields = ('original_sound_volume', 'added_sound_volume')
    if content_type != 'Video' and any(field in kwargs for field in fields):
        raise ShortsError('Audio volume controls are available for Video Shorts only.')
    return tuple(parse_volume(kwargs[field], field=field) if field in kwargs else None for field in fields)


def _update_audio_settings(doc, user, kwargs):
    original, added = _requested_audio_volumes(kwargs, doc.content_type)
    trim = parse_sound_trim(kwargs)
    if not any(field in kwargs for field in ('sound_id', 'original_sound_volume', 'added_sound_volume', 'sound_start_ms', 'sound_end_ms')):
        return False
    if doc.content_type == 'Video' and doc.lifecycle_status not in {'Draft', 'Failed'}:
        raise ShortsConflictError('Audio can only change before resubmission.', code='SHORTS_INVALID_STATE')
    existing = frappe.db.get_value('AOS Short Sound', {'short': doc.name},
                                   ['name', 'sound', 'volume', 'is_original_audio', 'start_ms', 'duration_ms'], as_dict=True)
    before = str(existing.sound) if existing and not int(existing.is_original_audio or 0) else None
    after = _validate_sound(kwargs['sound_id']) if 'sound_id' in kwargs else before
    if added is not None and not after:
        raise ShortsError('added_sound_volume requires a selected sound.')
    timing = _validate_selected_trim(after, trim)
    old_timing = (int(getattr(existing, 'start_ms', 0) or 0), int(getattr(existing, 'duration_ms', 0) or 0)) if before else None
    timing_changed = timing is not None and timing != old_timing
    old_added = float(existing.volume if existing.volume is not None else 1.0) if before else None
    sound_changed = 'sound_id' in kwargs and before != after
    volume_changed = added is not None and added != old_added
    old_original = float(doc.original_sound_volume if doc.original_sound_volume is not None else 1.0)
    original_changed = original is not None and original != old_original
    if not (sound_changed or volume_changed or original_changed or timing_changed):
        return False
    if sound_changed or volume_changed or timing_changed:
        if timing is None:
            _replace_sound(doc.name, after, volume=added)
        else:
            _replace_sound(doc.name, after, volume=added, timing=timing)
    if original_changed:
        doc.original_sound_volume = original
        # A muted video must not advertise an extracted original Sound.
        if original == 0 and existing and int(existing.is_original_audio or 0) and not sound_changed:
            frappe.delete_doc('AOS Short Sound', existing.name, ignore_permissions=True)
    if doc.content_type == 'Video':
        # Invalidate any old processing generation, including failed attempts.
        frappe.db.sql(
            """UPDATE `tabAOS Video Processing Job`
               SET status='Cancelled', active_key=NULL, lease_owner=NULL,
                   lease_expires_at=NULL, completed_at=NOW()
               WHERE short=%s AND status IN ('Queued','Processing','Retry Waiting')""", (doc.name,))
        if doc.processing_status == 'Ready' or any(getattr(doc, field, None) for field in (
            'playback_media', 'playback_manifest_media', 'poster_media', 'download_media',
            'storyboard_media', 'storyboard_manifest_media')):
            _release_derived_video_media(doc, user)
        doc.processing_generation = int(doc.processing_generation or 0) + 1
        doc.processing_status = 'Queued'
        doc.processing_error = None
    return True


def _attach_video(short,user,media_id):
    media=MediaService(); media.validate_media_for_use(media_id=media_id,user=user,purpose='short_video_raw')
    attached=media.attach_media(media_id=media_id,user=user,purpose='short_video_raw',attached_doctype='AOS Short',attached_name=short.name,attached_field='raw_video_media')
    short.raw_video_media=attached.name


def _release_derived_video_media(short, user: str) -> None:
    """Release generated Short assets through the hardened Media lifecycle.

    Reprocessing must not merely clear Link fields: Media enforces one derived
    asset per purpose/resource, so stale attachments would otherwise block the
    next generation and leave inaccessible public objects attached forever.
    """
    fields = (
        "playback_media",
        "playback_manifest_media",
        "download_media",
        "poster_media",
        "storyboard_media",
        "storyboard_manifest_media",
    )
    service = MediaService()
    released: set[str] = set()
    for fieldname in fields:
        media_id = str(getattr(short, fieldname, "") or "").strip()
        if media_id and media_id not in released:
            service.release_media(
                media_id=media_id,
                user=user,
                attached_doctype="AOS Short",
                attached_name=short.name,
                system=True,
            )
            released.add(media_id)
        setattr(short, fieldname, None)
    if str(getattr(short, "cover_media", "") or "").strip() in released:
        short.cover_media = None


def _replace_photos(short,user,media_ids:list[str]):
    media=MediaService(); unique=[]
    for mid in media_ids:
        mid=str(mid or '').strip()
        if mid and mid not in unique: unique.append(mid)
    if not unique or len(unique)>MAX_PHOTOS: raise ShortsError('Photo Short requires 1-10 photos.',code='SHORTS_INVALID_REQUEST')
    current=frappe.get_all('AOS Short Photo',filters={'short':short.name},fields=['name','media','position'])
    current_by_media={str(r.media):r for r in current}
    for mid in unique: media.validate_media_for_use(media_id=mid,user=user,purpose='short_photo',attached_doctype='AOS Short',attached_name=short.name)
    for r in current:
        if str(r.media) not in unique:
            frappe.delete_doc('AOS Short Photo',r.name,ignore_permissions=True)
            media.release_media(media_id=r.media,user=user,attached_doctype='AOS Short',attached_name=short.name)
    for pos,mid in enumerate(unique):
        if mid in current_by_media: frappe.db.set_value('AOS Short Photo',current_by_media[mid].name,'position',pos,update_modified=False)
        else:
            media.attach_media(media_id=mid,user=user,purpose='short_photo',attached_doctype='AOS Short',attached_name=short.name,attached_field='photos')
            frappe.get_doc({'doctype':'AOS Short Photo','short':short.name,'media':mid,'position':pos}).insert(ignore_permissions=True)
    if not short.cover_media or short.cover_media not in unique: short.cover_media=unique[0]


def create_short(**kwargs):
    user=_user(); _rate('create',user=user,limit=20)
    content_type=str(kwargs.get('content_type') or 'Video').strip().title()
    if content_type not in {'Video','Photo'}: raise ShortsError('Invalid content type.')
    caption=_normalize_caption(kwargs.get('caption')); tags=_normalize_hashtags(kwargs.get('hashtags')); mentions=_account_ids(kwargs.get('mention_account_ids')); ads=_public_ad_names(kwargs.get('ad_ids'),user); sound=_validate_sound(kwargs.get('sound_id'))
    original, added = _requested_audio_volumes(kwargs, content_type)
    if added is not None and not sound: raise ShortsError('added_sound_volume requires a selected sound.')
    timing = _validate_selected_trim(sound, parse_sound_trim(kwargs))
    doc=frappe.get_doc({'doctype':'AOS Short','original_sound_volume':original if original is not None else 1.0,'content_type':content_type,'lifecycle_status':'Draft','processing_status':'Queued' if content_type=='Video' else 'Not Required','moderation_status':'Draft','caption':caption,'audience':str(kwargs.get('audience') or 'everyone').strip().lower(),'allow_comments':1 if parse_bool(kwargs.get('allow_comments'),True) else 0,'allow_downloads':1 if parse_bool(kwargs.get('allow_downloads'),False) else 0,'allow_reuse':1 if parse_bool(kwargs.get('allow_reuse'),True) else 0,'allow_side_by_side':1 if parse_bool(kwargs.get('allow_side_by_side'),True) else 0,'allow_segment_reuse':1 if parse_bool(kwargs.get('allow_segment_reuse'),True) else 0})
    doc.insert(ignore_permissions=True)
    if content_type=='Video':
        raw=str(kwargs.get('raw_video_media') or '').strip()
        if not raw: raise ShortsError('Video Short requires raw video Media.',code='SHORTS_INVALID_REQUEST')
        _attach_video(doc,user,raw)
    else: _replace_photos(doc,user,[str(x) for x in parse_json_list(kwargs.get('photo_media_ids'),field='photo_media_ids',max_items=MAX_PHOTOS)])
    _replace_hashtags(doc.name,tags); _replace_mentions(doc.name,mentions,user); _replace_ads(doc.name,ads); _replace_sound(doc.name,sound,volume=added,timing=timing)
    doc.save(ignore_permissions=True); classify_short(doc.name,source='combined')
    return ok('Short draft created.',serialize_owner_short(doc,viewer=user))


def update_short(**kwargs):
    user=_user(); _rate('update',user=user,limit=40); doc=_owned_short(kwargs.get('short_id'),user,lock=True); _check_version(doc,kwargs.get('version'))
    if doc.lifecycle_status in {'Deleted','Rejected','Hidden'}: raise ShortsConflictError('Short cannot be edited in its current state.',code='SHORTS_INVALID_STATE')
    changed=False; moderation_sensitive=False
    if 'caption' in kwargs:
        value=_normalize_caption(kwargs.get('caption'))
        if str(doc.caption or '')!=value:
            doc.caption=value; changed=True; moderation_sensitive=True
    if 'audience' in kwargs:
        value=str(kwargs.get('audience') or '').strip().lower()
        if doc.audience!=value: doc.audience=value; changed=True
    for arg,attr,default in [('allow_comments','allow_comments',True),('allow_downloads','allow_downloads',False),('allow_reuse','allow_reuse',True),('allow_side_by_side','allow_side_by_side',True),('allow_segment_reuse','allow_segment_reuse',True)]:
        if arg in kwargs:
            value=1 if parse_bool(kwargs.get(arg),default) else 0
            if int(getattr(doc,attr,0) or 0)!=value: setattr(doc,attr,value); changed=True
    if 'hashtags' in kwargs:
        new_tags=_normalize_hashtags(kwargs.get('hashtags'))
        old_tags=[str(r.hashtag) for r in frappe.get_all('AOS Short Hashtag',filters={'short':doc.name},fields=['hashtag'],order_by='hashtag asc')]
        if sorted(old_tags)!=sorted(new_tags): _replace_hashtags(doc.name,new_tags); changed=True; moderation_sensitive=True
    if 'mention_account_ids' in kwargs:
        new_mentions=_account_ids(kwargs.get('mention_account_ids'))
        old_mentions=[str(r.mentioned_account) for r in frappe.get_all('AOS Short Mention',filters={'short':doc.name,'source_type':'caption'},fields=['mentioned_account'])]
        if sorted(old_mentions)!=sorted(new_mentions): _replace_mentions(doc.name,new_mentions,user); changed=True; moderation_sensitive=True
    if 'ad_ids' in kwargs:
        new_ads=_public_ad_names(kwargs.get('ad_ids'),user); new_ad_names=[name for name,_ in new_ads]
        old_ads=[str(r.ad) for r in frappe.get_all('AOS Short Ad',filters={'short':doc.name},fields=['ad'],order_by='position asc,name asc')]
        if old_ads!=new_ad_names: _replace_ads(doc.name,new_ads); changed=True; moderation_sensitive=True
    if _update_audio_settings(doc,user,kwargs):
        changed=True; moderation_sensitive=True
    if "raw_video_media" in kwargs:
        if doc.content_type != "Video" or doc.lifecycle_status not in {"Draft", "Failed"}:
            raise ShortsConflictError("Raw video can only change in a draft or failed Short.", code="SHORTS_INVALID_STATE")
        new_media = str(kwargs.get("raw_video_media") or "").strip()
        if not new_media:
            raise ShortsError("raw_video_media is required.", code="SHORTS_INVALID_REQUEST")
        old_media = str(doc.raw_video_media or "")
        if new_media != old_media:
            media = MediaService()
            media.validate_media_for_use(media_id=new_media, user=user, purpose="short_video_raw")
            # The owner has already been authenticated and the Short locked.
            # This bypass applies to the controlled internal replacement only.
            attached = media.attach_media(
                media_id=new_media, user=user, purpose="short_video_raw",
                attached_doctype="AOS Short", attached_name=doc.name,
                attached_field="raw_video_media", replacing_media_id=old_media or None,
                system=True,
            )
            frappe.db.sql(
                """UPDATE `tabAOS Video Processing Job`
                   SET status='Cancelled', active_key=NULL, lease_owner=NULL,
                       lease_expires_at=NULL, completed_at=NOW()
                   WHERE short=%s AND status IN ('Queued','Processing','Retry Waiting')""",
                (doc.name,),
            )
            _release_derived_video_media(doc, user)
            if old_media:
                media.release_media(
                    media_id=old_media, user=user, attached_doctype="AOS Short",
                    attached_name=doc.name, replacement_media_id=attached.name,
                    system=True,
                )
            doc.raw_video_media = attached.name
            doc.processing_generation = int(doc.processing_generation or 0) + 1
            doc.processing_status = "Queued"
            doc.processing_error = None
            doc.duration_seconds = None
            doc.lifecycle_status = "Draft"
            doc.moderation_status = "Draft"
            doc.moderation_reason = None
            doc.moderation_generation = int(doc.moderation_generation or 0) + 1
            changed = True
            moderation_sensitive = True
    if 'photo_media_ids' in kwargs:
        if doc.content_type!='Photo' or doc.lifecycle_status not in {'Draft','Failed'}: raise ShortsConflictError('Photos cannot change now.',code='SHORTS_INVALID_STATE')
        _replace_photos(doc,user,[str(x) for x in parse_json_list(kwargs.get('photo_media_ids'),field='photo_media_ids',max_items=MAX_PHOTOS)]); changed=True; moderation_sensitive=True
    if 'cover_media_id' in kwargs:
        cover=str(kwargs.get('cover_media_id') or '').strip()
        allowed={str(r.media) for r in frappe.get_all('AOS Short Photo',filters={'short':doc.name},fields=['media'])} if doc.content_type=='Photo' else {str(doc.poster_media or '')}
        if cover not in allowed: raise ShortsError('Invalid Short cover.',code='SHORTS_INVALID_REQUEST')
        if str(doc.cover_media or '')!=cover: doc.cover_media=cover; changed=True; moderation_sensitive=True
    if changed:
        from .publication import background_publication_enabled, begin_moderation
        if doc.lifecycle_status == 'Published' and moderation_sensitive and doc.moderation_status in {'Flagged','Error'}:
            raise ShortsConflictError('Content edits require manual review first.', code='SHORTS_INVALID_STATE')
        # A non-content edit must not orphan the current moderation job. Its
        # callback is revision-bound, so replace the job for pending content.
        requeue = doc.lifecycle_status == 'Published' and (
            doc.moderation_status == 'Background Pending' or (moderation_sensitive and background_publication_enabled())
        )
        doc.revision=int(doc.revision or 0)+1
        if not requeue and (doc.lifecycle_status in {'Pending Review','Failed'} or (doc.lifecycle_status=='Published' and moderation_sensitive)):
            doc.lifecycle_status='Draft'; doc.moderation_status='Draft'; doc.moderation_reason=None; doc.moderation_generation=int(doc.moderation_generation or 0)+1
            doc.moderation_decided_by=None; doc.moderation_decided_at=None
        doc.save(ignore_permissions=True); classify_short(doc.name,source='combined')
        if requeue:
            begin_moderation(doc, source='short_edit', already_published=True)
    return ok('Short updated.',serialize_owner_short(doc,viewer=user))


def submit_short(**kwargs):
    user=_user(); _rate('submit',user=user,limit=15); doc=_owned_short(kwargs.get('short_id'),user,lock=True); _check_version(doc,kwargs.get('version'))
    if doc.lifecycle_status=='Published': return ok('Short is already published.',serialize_owner_short(doc,viewer=user))
    if doc.lifecycle_status=='Pending Review' and doc.moderation_status=='Pending': return ok('Short is already pending review.',serialize_owner_short(doc,viewer=user))
    if doc.lifecycle_status in {'Deleted','Rejected','Hidden'}: raise ShortsConflictError('Short cannot be submitted.',code='SHORTS_INVALID_STATE')
    if doc.content_type=='Photo' and not frappe.db.exists('AOS Short Photo',{'short':doc.name}): raise ShortsConflictError('Photo Short is incomplete.',code='SHORTS_INVALID_STATE')
    classify_short(doc.name,source='combined')
    if doc.content_type=='Video' and doc.processing_status!='Ready':
        from .processing import enqueue_processing_job
        job=enqueue_processing_job(short=doc,operation='Process',idempotency_key=str(kwargs.get('idempotency_key') or '').strip() or None,force_new_generation=doc.processing_status=='Failed')
        doc.reload(); return ok('Short processing queued.',{'short':serialize_owner_short(doc,viewer=user),'processing_job_id':job.name})
    _begin_moderation(doc)
    return ok('Short published.' if doc.lifecycle_status == 'Published' else 'Short submitted for review.',serialize_owner_short(doc,viewer=user))


def _begin_moderation(doc):
    from .publication import begin_moderation
    begin_moderation(doc, source='short_submit')


def delete_short(**kwargs):
    user=_user(); _rate('delete',user=user,limit=20); doc=_owned_short(kwargs.get('short_id'),user,lock=True); _check_version(doc,kwargs.get('version'))
    if doc.lifecycle_status != "Deleted":
        frappe.db.sql(
            """UPDATE `tabAOS Video Processing Job`
               SET status='Cancelled', active_key=NULL, lease_owner=NULL,
                   lease_expires_at=NULL, completed_at=NOW()
               WHERE short=%s AND status IN ('Queued','Processing','Retry Waiting')""",
            (doc.name,),
        )
        doc.lifecycle_status = "Deleted"
        if doc.processing_status in {"Queued", "Processing", "Retry Waiting"}:
            doc.processing_status = "Cancelled"
        doc.moderation_status = "Hidden"
        doc.moderation_generation = int(doc.moderation_generation or 0) + 1
        doc.deleted_at = now_datetime()
        doc.save(ignore_permissions=True)
    return ok('Short deleted.',{'id':doc.name,'lifecycle_status':'Deleted'})


def retry_processing(**kwargs):
    user=_user(); _rate('retry',user=user,limit=10); doc=_owned_short(kwargs.get('short_id'),user,lock=True)
    if doc.content_type!='Video' or doc.processing_status!='Failed' or doc.lifecycle_status in {'Deleted','Hidden','Rejected'}: raise ShortsConflictError('Short is not eligible for retry.',code='SHORTS_INVALID_STATE')
    from .processing import enqueue_processing_job
    job=enqueue_processing_job(short=doc,operation='Process',idempotency_key=str(kwargs.get('idempotency_key') or '').strip() or None,force_new_generation=True)
    return ok('Processing retry queued.',{'short_id':doc.name,'processing_job_id':job.name})


def get_short(**kwargs):
    viewer=_user(required=False); sid=str(kwargs.get('short_id') or '')
    if not frappe.db.exists('AOS Short',sid): raise ShortsNotFoundError()
    doc=frappe.get_doc('AOS Short',sid)
    if parse_bool(kwargs.get('publication_status')):
        if viewer == 'Guest' or viewer != doc.owner: raise ShortsNotFoundError()
        _rate('publication_status', user=viewer, limit=60)
        from .publication_status import publication_status
        return ok('Publication status loaded.', publication_status(doc, viewer=viewer))
    if not can_view(doc, viewer=viewer): raise ShortsNotFoundError()
    if viewer==doc.owner: return ok('Short loaded.',serialize_owner_short(doc,viewer=viewer))
    row={f:getattr(doc,f,None) for f in PUBLIC_FIELDS}
    return ok('Short loaded.',serialize_short_rows([row],viewer=None if viewer=='Guest' else viewer)[0])


def my_shorts(**kwargs):
    user=_user(); limit=_limit(kwargs.get('limit')); status=str(kwargs.get('status') or '').strip(); cursor=decode_cursor(kwargs.get('cursor')); filters={'owner':user}
    if status: filters['lifecycle_status']=status
    if cursor.get('created') and cursor.get('id'):
        rows=frappe.db.sql('''SELECT * FROM `tabAOS Short` WHERE owner=%(user)s %(status)s AND (creation < %(created)s OR (creation=%(created)s AND name < %(id)s)) ORDER BY creation DESC,name DESC LIMIT %(limit)s'''.replace('%(status)s','AND lifecycle_status=%(lifecycle)s' if status else ''),{'user':user,'lifecycle':status,'created':cursor.get('created'),'id':cursor.get('id'),'limit':limit+1},as_dict=True)
    else:
        rows=frappe.get_all('AOS Short',filters=filters,fields=['*'],order_by='creation desc,name desc',limit=limit+1)
    more=len(rows)>limit; rows=rows[:limit]; items=[serialize_owner_short(frappe.get_doc('AOS Short',r.name),viewer=user) for r in rows]
    nxt=encode_cursor({'created':str(rows[-1].creation),'id':rows[-1].name}) if more and rows else None
    return ok('Shorts loaded.',{'items':items,'next_cursor':nxt})


def profile_shorts(**kwargs):
    viewer = _user(required=False)
    user = None if viewer == "Guest" else viewer
    _rate("profile", user=user, limit=120)
    account_id = str(kwargs.get("account_id") or "").strip().upper()
    owner = resolve_account_reference(account_id)
    if not owner:
        raise ShortsNotFoundError("Profile is unavailable.")
    collection = str(kwargs.get("collection") or "posts").strip().lower()
    if collection not in {"posts", "reposted"}:
        raise ShortsError("Invalid profile collection.", code="SHORTS_INVALID_REQUEST")
    limit = _limit(kwargs.get("limit"))

    if collection == "reposted":
        # Public reposts are a projection of the requested profile owner's
        # relations, *not* the requesting viewer's own repost collection.
        # Blocked/unavailable profiles cannot expose other creators' Shorts.
        from aos.services.shorts.policy import creator_is_available
        from aos.services.social.serializers import relationship_map

        if not creator_is_available(owner):
            raise ShortsNotFoundError("Profile is unavailable.")
        if user and user != owner:
            relation = relationship_map(
                repository=SocialRepository(), viewer=user, targets=[owner]
            ).get(owner) or {}
            if relation.get("is_blocked"):
                raise ShortsNotFoundError("Profile is unavailable.")

        def fetch(position, size):
            clause = ""
            params = {"owner": owner, "limit": size}
            if position.get("created") and position.get("id"):
                clause = "AND (r.creation < %(created)s OR (r.creation=%(created)s AND r.name < %(id)s))"
                params.update(position)
            return frappe.db.sql(
                f"""SELECT s.*, r.creation AS created, r.name AS id
                    FROM `tabAOS Short Repost` r
                    INNER JOIN `tabAOS Short` s ON s.name=r.short
                    WHERE r.user=%(owner)s AND s.lifecycle_status='Published'
                    AND s.moderation_status IN ('Approved','Background Pending','Flagged','Error')
                    AND s.processing_status IN ('Ready','Not Required') {clause}
                    ORDER BY r.creation DESC,r.name DESC LIMIT %(limit)s""",
                params, as_dict=True,
            )

        order_fields = ("created", "id")
    else:
        def fetch(position, size):
            clause = ""
            params = {"owner": owner, "limit": size}
            if position.get("posted") and position.get("id"):
                clause = "AND (s.posted_on < %(posted)s OR (s.posted_on=%(posted)s AND s.name < %(id)s))"
                params.update(position)
            return frappe.db.sql(
                f"""SELECT s.*, s.name AS id, s.posted_on AS posted FROM `tabAOS Short` s
                     WHERE s.owner=%(owner)s AND s.lifecycle_status='Published'
                     AND s.moderation_status IN ('Approved','Background Pending','Flagged','Error')
                     AND s.processing_status IN ('Ready','Not Required') {clause}
                     ORDER BY s.posted_on DESC,s.name DESC LIMIT %(limit)s""",
                params, as_dict=True,
            )

        order_fields = ("posted", "id")

    page = visible_page(fetch=fetch, limit=limit, viewer=user, order_fields=order_fields,
                        cursor=decode_cursor(kwargs.get("cursor")), distributable=True)
    return ok("Profile Shorts loaded.", {"account_id": account_id, **page})



def get_profile_likes(**kwargs):
    """One authoritative public-profile total for both owner and viewer.

    Only Published, Approved, Ready/Not Required, everyone-audience Shorts
    contribute. This stable public total does not reveal likes on private,
    followers-only, friends-only, draft, rejected or deleted Shorts.
    """
    viewer = _user()
    _rate("profile_likes", user=viewer, limit=90)
    account_id = str(kwargs.get("account_id") or "").strip().upper()
    if not account_id:
        raise ShortsError("A profile account ID is required.", code="SHORTS_INVALID_REQUEST")
    owner = resolve_account_reference(account_id)
    if not owner:
        raise ShortsNotFoundError("Profile is unavailable.")

    from .policy import creator_is_available
    from aos.services.social.serializers import relationship_map

    if not creator_is_available(owner):
        raise ShortsNotFoundError("Profile is unavailable.")
    if viewer != owner:
        relation = relationship_map(
            repository=SocialRepository(), viewer=viewer, targets=[owner]
        ).get(owner) or {}
        if relation.get("is_blocked") or not relation.get("can_view_profile", True):
            raise ShortsNotFoundError("Profile is unavailable.")

    totals = frappe.db.sql(
        """SELECT COUNT(*) AS total_shorts,
                  COALESCE(SUM(GREATEST(COALESCE(like_count, 0), 0)), 0) AS total_likes
             FROM `tabAOS Short`
            WHERE owner=%s AND lifecycle_status='Published'
              AND moderation_status IN ('Approved','Background Pending','Flagged','Error')
              AND processing_status IN ('Ready', 'Not Required')
              AND audience='everyone'""",
        (owner,), as_dict=True,
    )[0]
    return ok("Profile likes loaded.", {
        "account_id": account_id,
        "total_likes": int(totals.total_likes or 0),
        "total_shorts": int(totals.total_shorts or 0),
    })


def search_shorts(**kwargs):
    """Discover published Shorts by caption or hashtag, ranked and keyset-paged.

    Search operates on the same public/distributable projection as the For You
    and hashtag feeds. Query scope is authenticated in the cursor so a caller
    cannot reuse a page token with a different query, content type, or mode.
    """
    from .errors import ShortsCursorError

    viewer = _user(required=False)
    user = None if viewer == "Guest" else viewer
    _rate("search", user=user, limit=60)

    raw_query = kwargs.get("q")
    if not isinstance(raw_query, str):
        raise ShortsError("Invalid search query.", code="SHORTS_INVALID_REQUEST")
    query = " ".join(raw_query.strip().split())
    if len(query) < 2 or len(query) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in query):
        raise ShortsError("Search query must contain 2–100 characters.", code="SHORTS_INVALID_REQUEST")

    content_type = str(kwargs.get("content_type") or "").strip()
    if content_type and content_type not in {"Video", "Photo"}:
        raise ShortsError("Invalid Short content type.", code="SHORTS_INVALID_REQUEST")
    mode = str(kwargs.get("mode") or "").strip().lower()
    if mode and mode not in CONTENT_MODES:
        raise ShortsError("Invalid Shorts mode.", code="SHORTS_INVALID_REQUEST")
    if kwargs.get("limit") in (0, "0", 0.0, False):
        raise ShortsError("Invalid limit.", code="SHORTS_INVALID_REQUEST")
    limit = _limit(kwargs.get("limit"))

    # Escape SQL LIKE wildcard characters *as literals*; user strings are
    # always DB parameters and never interpolated into SQL identifiers/code.
    escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    normalized_tag = (query[1:] if query.startswith("#") else query).casefold()
    escaped_tag = normalized_tag.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    scope = hashlib.sha256(
        json.dumps([query.casefold(), content_type, mode], ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()[:32]
    cursor = decode_cursor(kwargs.get("cursor"))
    if cursor:
        if (
            cursor.get("scope") != scope
            or not isinstance(cursor.get("relevance"), int)
            or cursor["relevance"] not in (1, 2, 3)
            or not cursor.get("posted")
            or not cursor.get("id")
        ):
            raise ShortsCursorError()

    def fetch(position, size):
        params = {
            "caption_pattern": f"%{escaped}%",
            "tag_pattern": f"%{escaped_tag}%",
            "exact_tag": normalized_tag,
            "limit": size,
        }
        type_filter = ""
        if content_type:
            type_filter = "AND s.content_type=%(content_type)s"
            params["content_type"] = content_type
        mode_filter = ""
        if mode:
            mode_filter = """AND EXISTS (
                SELECT 1 FROM `tabAOS Short Mode` m
                WHERE m.short=s.name AND m.mode=%(mode)s
            )"""
            params["mode"] = mode
        after = ""
        if position.get("relevance") is not None:
            after = """AND (
                ranked.relevance < %(relevance)s OR
                (ranked.relevance = %(relevance)s AND (
                    ranked.posted < %(posted)s OR
                    (ranked.posted = %(posted)s AND ranked.id < %(id)s)
                ))
            )"""
            params.update({
                "relevance": int(position["relevance"]),
                "posted": position["posted"],
                "id": position["id"],
            })
        return frappe.db.sql(
            f"""SELECT ranked.* FROM (
                SELECT s.*,s.posted_on AS posted,s.name AS id,
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM `tabAOS Short Hashtag` h
                            WHERE h.short=s.name AND h.hashtag=%(exact_tag)s
                        ) THEN 3
                        WHEN COALESCE(s.caption,'') LIKE %(caption_pattern)s ESCAPE '!' THEN 2
                        ELSE 1
                    END AS relevance
                FROM `tabAOS Short` s
                WHERE s.lifecycle_status='Published'
                  AND s.moderation_status IN ('Approved','Background Pending','Flagged','Error')
                  AND s.processing_status IN ('Ready','Not Required')
                  AND s.posted_on IS NOT NULL
                  {type_filter} {mode_filter}
                  AND (
                    COALESCE(s.caption,'') LIKE %(caption_pattern)s ESCAPE '!'
                    OR EXISTS (
                        SELECT 1 FROM `tabAOS Short Hashtag` h
                        WHERE h.short=s.name AND h.hashtag LIKE %(tag_pattern)s ESCAPE '!'
                    )
                  )
            ) ranked
            WHERE 1=1 {after}
            ORDER BY ranked.relevance DESC,ranked.posted DESC,ranked.id DESC
            LIMIT %(limit)s""",
            params,
            as_dict=True,
        )

    page = visible_page(
        fetch=fetch, limit=limit, viewer=user,
        order_fields=("relevance", "posted", "id"), cursor=cursor,
        distributable=True, cursor_scope=scope,
    )
    return ok("Shorts search complete.", {
        "query": query, "content_type": content_type or None,
        "mode": mode or None, **page,
    })


def _candidate_rows(*,mode:str|None,viewer:str|None,pool=360):
    params={'limit':pool}; mode_clause=''
    if mode:
        mode_clause='AND EXISTS (SELECT 1 FROM `tabAOS Short Mode` sm WHERE sm.short=s.name AND sm.mode=%(mode)s)'
        params['mode']=mode
    feedback=''
    if viewer:
        feedback='AND NOT EXISTS (SELECT 1 FROM `tabAOS Short Feedback` sf WHERE sf.short=s.name AND sf.user=%(viewer)s AND sf.feedback_type=\'not_interested\')'; params['viewer']=viewer
    return frappe.db.sql(f'''SELECT s.* FROM `tabAOS Short` s WHERE s.lifecycle_status='Published' AND s.moderation_status IN ('Approved','Background Pending','Flagged','Error') AND s.processing_status IN ('Ready','Not Required') {mode_clause} {feedback} ORDER BY s.ranking_score DESC,s.posted_on DESC,s.name DESC LIMIT %(limit)s''',params,as_dict=True)


def _bounded_affinity(user: str) -> dict[str, Any]:
    """Build a bounded viewer-interest projection from durable Shorts signals."""
    source_scores: dict[str, float] = defaultdict(float)
    view_watch: dict[str, int] = {}

    for row in frappe.get_all(
        "AOS Short View",
        filters={"user": user},
        fields=["short", "watch_ms"],
        order_by="last_seen_at desc",
        limit=400,
    ):
        sid = str(row.short)
        view_watch[sid] = max(view_watch.get(sid, 0), int(row.watch_ms or 0))

    relation_weights = (
        ("AOS Short Like", 2.0),
        ("AOS Short Save", 3.0),
        ("AOS Short Repost", 3.2),
    )
    for doctype, weight in relation_weights:
        for row in frappe.get_all(
            doctype,
            filters={"user": user},
            fields=["short"],
            order_by="creation desc",
            limit=300,
        ):
            source_scores[str(row.short)] += weight

    comment_rows = frappe.db.sql(
        """SELECT short, COUNT(*) AS n
             FROM `tabAOS Short Comment`
            WHERE user=%s AND status='active'
            GROUP BY short
            ORDER BY MAX(creation) DESC
            LIMIT 250""",
        (user,),
        as_dict=True,
    )
    for row in comment_rows:
        source_scores[str(row.short)] += min(3, int(row.n or 0)) * 1.2

    event_weights = {
        "qualified_view": 0.4,
        "complete": 2.4,
        "rewatch": 3.0,
        "early_skip": -2.8,
        "share": 2.8,
        "follow_from_content": 4.0,
    }
    events = frappe.get_all(
        "AOS Short Event",
        filters={"user": user, "event_type": ["in", list(event_weights)]},
        fields=["short", "event_type"],
        order_by="creation desc",
        limit=700,
    )
    seen_events: set[tuple[str, str]] = set()
    for row in events:
        key = (str(row.short), str(row.event_type))
        if key in seen_events:
            continue
        seen_events.add(key)
        source_scores[key[0]] += event_weights.get(key[1], 0.0)

    for row in frappe.get_all(
        "AOS Short Feedback",
        filters={"user": user, "feedback_type": "not_interested"},
        fields=["short"],
        order_by="creation desc",
        limit=300,
    ):
        source_scores[str(row.short)] -= 6.0

    touched = sorted(set(source_scores) | set(view_watch))
    if not touched:
        return {"creator": {}, "mode": {}, "hashtag": {}, "sound": {}}
    short_rows = frappe.get_all(
        "AOS Short",
        filters={"name": ["in", touched]},
        fields=["name", "owner", "duration_seconds"],
        limit=len(touched),
    )
    short_map = {str(row.name): row for row in short_rows}
    for sid, watch_ms in view_watch.items():
        row = short_map.get(sid)
        if not row:
            continue
        duration_ms = max(1.0, float(row.duration_seconds or 0) * 1000.0)
        ratio = min(1.5, float(watch_ms) / duration_ms)
        source_scores[sid] += -0.8 if ratio < 0.15 else min(1.8, ratio * 1.5)

    creator: dict[str, float] = defaultdict(float)
    for sid, score in source_scores.items():
        row = short_map.get(sid)
        if row and row.owner:
            creator[str(row.owner)] += max(-6.0, min(10.0, float(score)))

    def metadata_scores(table: str, value_field: str) -> dict[str, float]:
        result: dict[str, float] = defaultdict(float)
        rows = frappe.db.sql(
            f"SELECT short, {value_field} AS value FROM `tab{table}` WHERE short IN %(ids)s",
            {"ids": tuple(touched)},
            as_dict=True,
        )
        for row in rows:
            value = str(row.value or "").strip()
            if value:
                result[value] += max(
                    -6.0,
                    min(10.0, float(source_scores.get(str(row.short), 0.0))),
                )
        return dict(result)

    return {
        "creator": dict(creator),
        "mode": metadata_scores("AOS Short Mode", "mode"),
        "hashtag": metadata_scores("AOS Short Hashtag", "hashtag"),
        "sound": metadata_scores("AOS Short Sound", "sound"),
    }


def _candidate_metadata(
    rows,
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, str]]:
    ids = [str(row.name) for row in rows]
    if not ids:
        return {}, {}, {}
    modes: dict[str, list[str]] = defaultdict(list)
    hashtags: dict[str, list[str]] = defaultdict(list)
    sounds: dict[str, str] = {}
    for row in frappe.db.sql(
        "SELECT short, mode FROM `tabAOS Short Mode` WHERE short IN %(ids)s",
        {"ids": tuple(ids)},
        as_dict=True,
    ):
        modes[str(row.short)].append(str(row.mode))
    for row in frappe.db.sql(
        "SELECT short, hashtag FROM `tabAOS Short Hashtag` WHERE short IN %(ids)s",
        {"ids": tuple(ids)},
        as_dict=True,
    ):
        hashtags[str(row.short)].append(str(row.hashtag))
    for row in frappe.db.sql(
        "SELECT short, sound FROM `tabAOS Short Sound` WHERE short IN %(ids)s",
        {"ids": tuple(ids)},
        as_dict=True,
    ):
        sounds[str(row.short)] = str(row.sound)
    return dict(modes), dict(hashtags), sounds


def _personalize(rows, user):
    if not rows:
        return []
    modes, hashtags, sounds = _candidate_metadata(rows)
    affinity = (
        _bounded_affinity(user)
        if user
        else {"creator": {}, "mode": {}, "hashtag": {}, "sound": {}}
    )
    followed: set[str] = set()
    if user:
        followed, _, _ = SocialRepository().relationship_sets(
            viewer=user,
            targets=[str(row.owner) for row in rows if row.owner],
        )
    now = now_datetime()
    scored = []
    for row in rows:
        sid = str(row.name)
        views = max(1.0, float(row.view_count or 0))
        impressions = max(views, float(row.impression_count or 0), 1.0)
        quality = (
            min(1.0, float(row.completion_count or 0) / views) * 1.3
            + min(1.0, float(row.rewatch_count or 0) / views) * 0.9
            - min(1.0, float(row.early_skip_count or 0) / impressions) * 1.2
            + min(1.0, float(row.like_count or 0) / views) * 0.7
            + min(1.0, float(row.comment_count or 0) / views) * 0.5
            + min(1.0, float(row.save_count or 0) / views) * 0.8
            + min(1.0, float(row.repost_count or 0) / views) * 0.7
            + min(1.0, float(row.share_count or 0) / views) * 0.7
        )
        try:
            age_hours = (
                max(0.0, (now - row.posted_on).total_seconds() / 3600.0)
                if row.posted_on
                else 0.0
            )
        except (TypeError, AttributeError):
            age_hours = 0.0
        freshness = 1.2 * math.exp(-age_hours / (24.0 * 7.0))
        base = (
            math.log1p(max(0.0, float(row.ranking_score or 0))) * 0.45
            + quality
            + freshness
        )
        personal = 0.0
        if user:
            creator_score = float(affinity["creator"].get(str(row.owner), 0.0))
            mode_score = sum(
                float(affinity["mode"].get(value, 0.0))
                for value in modes.get(sid, [])
            )
            tag_score = sum(
                float(affinity["hashtag"].get(value, 0.0))
                for value in hashtags.get(sid, [])
            )
            sound_score = float(affinity["sound"].get(sounds.get(sid, ""), 0.0))
            personal += math.tanh(creator_score / 8.0) * 1.8
            personal += math.tanh(mode_score / 12.0) * 0.8
            personal += math.tanh(tag_score / 12.0) * 0.7
            personal += math.tanh(sound_score / 8.0) * 0.8
            if str(row.owner) in followed:
                personal += 0.7
        scored.append((base + personal, row))

    scored.sort(
        key=lambda item: (
            item[0],
            str(item[1].posted_on or ""),
            str(item[1].name),
        ),
        reverse=True,
    )
    # Bounded creator diversity: at most two consecutive items per creator.
    pending = [row for _, row in scored]
    result = []
    last = None
    streak = 0
    while pending:
        pick = 0
        if last and streak >= 2:
            alternative = next(
                (index for index, row in enumerate(pending) if str(row.owner) != last),
                None,
            )
            if alternative is not None:
                pick = alternative
        row = pending.pop(pick)
        owner = str(row.owner)
        streak = streak + 1 if owner == last else 1
        last = owner
        result.append(row)
    return result


def _cached_fyp_page(
    ordered: list[str],
    *,
    start: int,
    limit: int,
    viewer: str | None,
    mode: str | None,
):
    """Hydrate cached order while rechecking current distribution/feed policy."""
    visible = []
    scan = start
    chunk_size = max(30, limit * 3)
    while scan < len(ordered) and len(visible) <= limit:
        chunk = ordered[scan : scan + chunk_size]
        rows = frappe.get_all(
            "AOS Short",
            filters={"name": ["in", chunk]},
            fields=["*"],
            limit=len(chunk),
        )
        by_id = {str(row.name): row for row in rows}
        excluded: set[str] = set()
        if viewer:
            excluded.update(
                str(row.short)
                for row in frappe.get_all(
                    "AOS Short Feedback",
                    filters={
                        "user": viewer,
                        "feedback_type": "not_interested",
                        "short": ["in", chunk],
                    },
                    fields=["short"],
                    limit=len(chunk),
                )
            )
        if mode:
            current_mode_ids = {
                str(row.short)
                for row in frappe.get_all(
                    "AOS Short Mode",
                    filters={"mode": mode, "short": ["in", chunk]},
                    fields=["short"],
                    limit=len(chunk),
                )
            }
            excluded.update(sid for sid in chunk if sid not in current_mode_ids)
        hydrated = [
            by_id[sid]
            for sid in chunk
            if sid in by_id and sid not in excluded
        ]
        allowed = filter_distributable_rows(hydrated, viewer=viewer)
        allowed_ids = {str(row.name) for row in allowed}
        for sid in chunk:
            if sid in allowed_ids:
                visible.append(by_id[sid])
                if len(visible) > limit:
                    break
        scan += len(chunk)
    return visible[:limit], len(visible) > limit


def feed_for_you(**kwargs):
    viewer = _user(required=False)
    user = None if viewer == "Guest" else viewer
    _rate("feed_foryou", user=user, limit=180)
    limit = _limit(kwargs.get("limit"), 10, 30)
    mode = str(kwargs.get("mode") or "").strip().lower() or None
    if mode and mode not in CONTENT_MODES:
        raise ShortsError("Invalid Content Mode.", code="SHORTS_INVALID_REQUEST")
    cursor = decode_cursor(kwargs.get("cursor"))
    cursor_mode = str(cursor.get("mode") or "").strip().lower() or None
    if cursor and cursor_mode != mode:
        raise ShortsError(
            "Feed cursor does not match Content Mode.",
            code="SHORTS_INVALID_CURSOR",
        )
    cache = frappe.cache()
    requested_session = str(cursor.get("session") or kwargs.get("session_id") or "").strip()
    if requested_session and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", requested_session):
        raise ShortsError("Invalid feed session.", code="SHORTS_INVALID_REQUEST")
    session = requested_session or uuid.uuid4().hex[:24]
    key = f'aos:shorts:feed:{user or request_ip()}:{mode or "all"}:{session}'
    ordered = cache.get_value(key)
    if not isinstance(ordered, list):
        _rate("feed_foryou_session", user=user, limit=30)
        candidates = filter_distributable_rows(
            _candidate_rows(mode=mode, viewer=user),
            viewer=user,
        )
        ordered = [str(row.name) for row in _personalize(candidates, user)][:180]
        cache.set_value(key, ordered, expires_in_sec=20 * 60)
    after = str(cursor.get("after") or "")
    start = ordered.index(after) + 1 if after in ordered else 0
    page, more = _cached_fyp_page(
        ordered,
        start=start,
        limit=limit,
        viewer=user,
        mode=mode,
    )
    if not page:
        return ok(
            "For You feed loaded.",
            {"items": [], "next_cursor": None, "session_id": session},
        )
    next_cursor = (
        encode_cursor(
            {
                "kind": "fyp",
                "session": session,
                "mode": mode or "",
                "after": page[-1].name,
            }
        )
        if more
        else None
    )
    return ok(
        "For You feed loaded.",
        {
            "items": serialize_short_rows(page, viewer=user),
            "next_cursor": next_cursor,
            "session_id": session,
        },
    )

def feed_following(**kwargs):
    user = _user()
    _rate("feed_following", user=user, limit=180)
    limit = _limit(kwargs.get("limit"), 10, 30)
    mode = str(kwargs.get("mode") or "").strip().lower()
    if mode and mode not in CONTENT_MODES:
        raise ShortsError("Invalid Content Mode.", code="SHORTS_INVALID_REQUEST")

    def fetch(position, size):
        params = {"user": user, "limit": size}
        clauses = []
        if mode:
            clauses.append("EXISTS (SELECT 1 FROM `tabAOS Short Mode` sm WHERE sm.short=s.name AND sm.mode=%(mode)s)")
            params["mode"] = mode
        if position.get("posted") and position.get("id"):
            clauses.append("(s.posted_on < %(posted)s OR (s.posted_on=%(posted)s AND s.name < %(id)s))")
            params.update(position)
        extra = " AND " + " AND ".join(clauses) if clauses else ""
        return frappe.db.sql(
            f"""SELECT s.*,s.posted_on AS posted,s.name AS id FROM `tabAOS Short` s
                INNER JOIN `tabAOS Follow` f ON f.following_user=s.owner AND f.follower_user=%(user)s
                WHERE s.lifecycle_status='Published' AND s.moderation_status IN ('Approved','Background Pending','Flagged','Error')
                AND s.processing_status IN ('Ready','Not Required') {extra}
                ORDER BY s.posted_on DESC,s.name DESC LIMIT %(limit)s""",
            params, as_dict=True,
        )

    page = visible_page(fetch=fetch, limit=limit, viewer=user, order_fields=("posted", "id"),
                        cursor=decode_cursor(kwargs.get("cursor")), distributable=True)
    return ok("Following feed loaded.", page)


def _reaction(doctype,counter,short_id,*,add:bool):
    user=_user(); _rate('reaction',user=user,limit=120); short=frappe.db.get_value('AOS Short',short_id,['name','owner','lifecycle_status','processing_status','moderation_status','audience'],as_dict=True)
    if not short or not can_view(short,viewer=user): raise ShortsNotFoundError()
    existing=frappe.db.get_value(doctype,{'short':short_id,'user':user},'name')
    changed=False
    if add and not existing:
        try: row=frappe.get_doc({'doctype':doctype,'short':short_id,'user':user}); row.insert(ignore_permissions=True); existing=row.name; changed=True
        except Exception:
            existing=frappe.db.get_value(doctype,{'short':short_id,'user':user},'name')
            if not existing: raise
    elif not add and existing: changed=_delete_once(doctype,{'short':short_id,'user':user})
    if doctype=='AOS Short Like' and add and changed and user!=short.owner:
        try: NotificationService.notify_short_like(user=short.owner,actor=user,short_id=short_id,event_identity=str(existing))
        except Exception: frappe.log_error(frappe.get_traceback(),'Short like notification failed')
    if doctype == 'AOS Short Repost' and add and changed and user != short.owner:
        from .notification_policy import engagement_notifications_enabled
        if engagement_notifications_enabled():
            try:
                NotificationService.notify_short_repost(user=short.owner, actor=user, short_id=short_id)
            except Exception:
                frappe.log_error(frappe.get_traceback(), 'Short repost notification failed')
    count=int(frappe.db.get_value('AOS Short',short_id,counter) or 0)
    return ok('Short reaction updated.',{'short_id':short_id,'active':bool(add),'changed':changed,'count':count})

def like_short(**kw): return _reaction('AOS Short Like','like_count',kw.get('short_id'),add=True)
def unlike_short(**kw): return _reaction('AOS Short Like','like_count',kw.get('short_id'),add=False)
def save_short(**kw): return _reaction('AOS Short Save','save_count',kw.get('short_id'),add=True)
def unsave_short(**kw): return _reaction('AOS Short Save','save_count',kw.get('short_id'),add=False)
def repost_short(**kw):
    response=_reaction('AOS Short Repost','repost_count',kw.get('short_id'),add=True)
    if response['data'].get('changed') and kw.get('note'): frappe.db.set_value('AOS Short Repost',{'short':kw.get('short_id'),'user':_user()},'note',str(kw.get('note'))[:500])
    return response
def undo_repost_short(**kw): return _reaction('AOS Short Repost','repost_count',kw.get('short_id'),add=False)


def list_short_likes(**kwargs):
    """Read current likes for one visible Short, without exposing internal identities."""
    from aos.services.accounts.identity import normalize_public_account_id

    from .identity import normalize_short_id

    viewer = _user()
    _rate("short_likes_list", user=viewer, limit=90)
    short_id = normalize_short_id(kwargs.get("short_id"))
    if not short_id:
        raise ShortsError("Invalid Short identifier.", code="SHORTS_INVALID_IDENTIFIER")
    raw_limit = kwargs.get("limit")
    if raw_limit not in (None, "") and (
        type(raw_limit) is not int and not (isinstance(raw_limit, str) and raw_limit.isascii() and raw_limit.isdigit())
        or raw_limit in (0, "0")
    ):
        raise ShortsError("Invalid limit.")
    limit = _limit(raw_limit)
    viewer_identity = serialize_internal_identity_map([viewer]).get(viewer) or {}
    viewer_account = normalize_public_account_id(viewer_identity.get("account_id"))
    if (
        not viewer_account
        or not viewer_identity.get("enabled")
        or viewer_identity.get("is_deleted")
        or viewer_identity.get("account_status") != "Active"
    ):
        raise ShortsPermissionError("An active AOS account is required.")
    short = frappe.db.get_value(
        "AOS Short", short_id,
        ["name", "owner", "lifecycle_status", "processing_status", "moderation_status", "audience", "like_count"],
        as_dict=True,
    )
    # Re-evaluate audience and bilateral block authorization on every page.
    if not short or not filter_viewable_rows([short], viewer=viewer):
        raise ShortsNotFoundError()

    return ok("Short likes loaded.", _list_likes_page(
        kwargs, viewer=viewer, viewer_account=viewer_account, target_id=short_id,
        doctype="AOS Short Like", target_field="short", scope_prefix="short_likes",
        like_count=short.get("like_count"), limit=limit,
    ))


def _list_likes_page(kwargs, *, viewer, viewer_account, target_id, doctype, target_field, scope_prefix, like_count, limit):
    from datetime import datetime

    from aos.services.accounts.identity import normalize_public_account_id
    from aos.services.social.serializers import relationship_map

    from .errors import ShortsCursorError

    if (doctype, target_field) not in {("AOS Short Like", "short"), ("AOS Short Comment Like", "comment")}:
        raise ValueError("Unsupported likes collection")
    scope = f"{scope_prefix}:{target_id}:{viewer_account}"
    raw_cursor = kwargs.get("cursor")
    params = {"target": target_id, "viewer": viewer, "limit": limit + 1}
    clause = ""
    if raw_cursor not in (None, ""):
        if not isinstance(raw_cursor, str) or len(raw_cursor) > 700 or not re.fullmatch(r"[A-Za-z0-9_-]+", raw_cursor):
            raise ShortsCursorError()
        position = decode_cursor(raw_cursor)
        if (
            encode_cursor(position) != raw_cursor
            or set(position) != {"scope", "created", "id"}
            or position.get("scope") != scope
            or not isinstance(position.get("created"), str)
            or not isinstance(position.get("id"), str)
            or not position["id"]
            or len(position["id"]) > 140
        ):
            raise ShortsCursorError()
        try:
            created = datetime.fromisoformat(position["created"])
            if created.tzinfo is not None:
                raise ValueError
        except ValueError as exc:
            raise ShortsCursorError() from exc
        params.update(created=created, id=position["id"])
        clause = "AND (l.creation < %(created)s OR (l.creation = %(created)s AND l.name < %(id)s))"

    # Filter unavailable accounts and both directions of blocks before LIMIT.
    # The Short and Comment Like keyset indexes support this access pattern.
    rows = frappe.db.sql(
        f"""SELECT l.name AS id, l.creation AS created, l.user,
                   COALESCE(p.is_verified, 0) AS is_verified
            FROM `tab{doctype}` l
            INNER JOIN `tabUser` u ON u.name = l.user
            INNER JOIN `tabAOS Profile` p ON p.user = l.user
            WHERE l.{target_field} = %(target)s AND u.enabled = 1
              AND COALESCE(NULLIF(p.account_status, ''), 'Active') = 'Active'
              AND NOT EXISTS (
                  SELECT 1 FROM `tabAOS User Block` b
                  WHERE b.status = 'Active'
                    AND ((b.blocker_user = %(viewer)s AND b.blocked_user = l.user)
                      OR (b.blocked_user = %(viewer)s AND b.blocker_user = l.user))
              ) {clause}
            ORDER BY l.creation DESC, l.name DESC LIMIT %(limit)s""",
        params, as_dict=True,
    )
    page = rows[:limit]
    targets = [row["user"] for row in page]
    identities = serialize_internal_identity_map(targets)
    relations = relationship_map(repository=SocialRepository(), viewer=viewer, targets=targets, identities=identities)
    items = []
    for row in page:
        target = row["user"]
        identity = identities.get(target) or {}
        relation = relations.get(target) or {}
        account_id = normalize_public_account_id(identity.get("account_id"))
        # Fail closed if a profile becomes unavailable or a block changes.
        if (
            not account_id
            or not identity.get("enabled")
            or identity.get("is_deleted")
            or identity.get("account_status") != "Active"
            or relation.get("is_blocked")
            or not relation.get("can_view_profile")
        ):
            continue
        items.append({
            "account_id": account_id,
            "display_name": identity.get("display_name"),
            "username": identity.get("username"),
            "avatar": identity.get("avatar"),
            "is_verified": bool(int(row["is_verified"] or 0)),
            "liked_at": str(row["created"]),
            **{key: relation[key] for key in (
                "is_self", "is_following", "is_followed_by", "is_friend",
                "relationship_status", "action_label", "can_follow", "can_view_profile",
            )},
        })
    next_cursor = (
        encode_cursor({"scope": scope, "created": str(page[-1]["created"]), "id": page[-1]["id"]})
        if len(rows) > limit and page else None
    )
    return {
        f"{target_field}_id": target_id,
        "like_count": max(0, int(like_count or 0)),
        "items": items,
        "next_cursor": next_cursor,
    }


def _user_collection(doctype: str, kwargs: dict, *, label: str):
    """Paginate one user's saved/liked/reposted relations with audience checks."""
    if doctype not in {"AOS Short Save", "AOS Short Like", "AOS Short Repost"}:
        raise ValueError("Unsupported collection")
    user = _user()
    _rate("collection", user=user, limit=120)
    limit = _limit(kwargs.get("limit"))

    def fetch(position, size):
        params = {"user": user, "limit": size}
        clause = ""
        if position.get("created") and position.get("id"):
            clause = "AND (r.creation < %(created)s OR (r.creation=%(created)s AND r.name < %(id)s))"
            params.update(position)
        return frappe.db.sql(
            f"""SELECT s.*,r.creation AS created,r.name AS id FROM `tab{doctype}` r
                INNER JOIN `tabAOS Short` s ON s.name=r.short WHERE r.user=%(user)s {clause}
                ORDER BY r.creation DESC,r.name DESC LIMIT %(limit)s""",
            params, as_dict=True,
        )

    return ok(f"{label} Shorts loaded.", visible_page(
        fetch=fetch, limit=limit, viewer=user, order_fields=("created", "id"),
        cursor=decode_cursor(kwargs.get("cursor")), distributable=False,
    ))


def saved_shorts(**kwargs):
    return _user_collection("AOS Short Save", kwargs, label="Saved")


def liked_shorts(**kwargs):
    return _user_collection("AOS Short Like", kwargs, label="Liked")


def reposted_shorts(**kwargs):
    return _user_collection("AOS Short Repost", kwargs, label="Reposted")


def not_interested(**kwargs):
    user=_user(); _rate('not_interested',user=user,limit=120); sid=kwargs.get('short_id'); short=frappe.db.get_value('AOS Short',sid,['name','owner','lifecycle_status','processing_status','moderation_status','audience'],as_dict=True)
    if not short or not can_view(short,viewer=user): raise ShortsNotFoundError()
    _insert_once('AOS Short Feedback',{'short':sid,'user':user,'feedback_type':'not_interested'},{'short':sid,'user':user,'feedback_type':'not_interested'})
    return ok('Feedback recorded.',{'short_id':sid,'feedback':'not_interested'})


def _serialize_comments(rows, viewer):
    users = sorted({str(r.user) for r in rows})
    ids = serialize_internal_identity_map(users)
    comment_ids = [str(r.name) for r in rows]
    liked, disliked = set(), set()
    if comment_ids and viewer and viewer != "Guest":
        filters = {"user": viewer, "comment": ["in", comment_ids]}
        liked = {str(r.comment) for r in frappe.get_all("AOS Short Comment Like", filters=filters, fields=["comment"], limit=len(comment_ids))}
        disliked = {str(r.comment) for r in frappe.get_all("AOS Short Comment Dislike", filters=filters, fields=["comment"], limit=len(comment_ids))}
    return [{
        "id": r.name, "short_id": r.short, "comment": r.comment,
        "parent_comment_id": r.parent_comment or None, "root_comment_id": r.root_comment or None,
        "reply_count": int(r.reply_count or 0), "like_count": int(r.like_count or 0),
        "liked": r.name in liked, "disliked": r.name in disliked, "created_at": r.creation,
        "author": {"account_id": ids.get(str(r.user), {}).get("account_id"),
                   "display_name": ids.get(str(r.user), {}).get("display_name") or "AOS User",
                   "avatar": ids.get(str(r.user), {}).get("avatar")},
    } for r in rows]


def create_comment(**kwargs):
    user=_user(); _rate('comment',user=user,limit=60); body=str(kwargs.get('comment') or '').strip(); parent=str(kwargs.get('parent_comment_id') or '').strip() or None
    if not body or len(body)>500: raise ShortsError('Invalid comment.',code='SHORTS_INVALID_REQUEST')
    from .engagement_notifications import notify_comment_mentions
    from .notification_policy import engagement_notifications_enabled

    mentions = _account_ids(kwargs.get('mention_account_ids'))
    row=frappe.get_doc({'doctype':'AOS Short Comment','short':kwargs.get('short_id'),'user':user,'parent_comment':parent,'comment':body,'status':'active'}); row.insert(ignore_permissions=True)
    if mentions:
        _replace_mentions(row.short, mentions, user, comment_id=row.name, source_type='reply' if parent else 'comment')
    short_owner=frappe.db.get_value('AOS Short',row.short,'owner')
    exact_context = engagement_notifications_enabled()
    try:
        if parent:
            parent_user=frappe.db.get_value('AOS Short Comment',parent,'user')
            if parent_user and parent_user!=user: NotificationService.notify_comment_reply(user=parent_user,actor=user,comment_id=parent,short_id=row.short,content=body,event_identity=row.name,reply_id=row.name if exact_context else None)
        elif short_owner and short_owner!=user: NotificationService.notify_short_comment(user=short_owner,actor=user,short_id=row.short,content=body,event_identity=row.name,comment_id=row.name if exact_context else None)
    except Exception: frappe.log_error(frappe.get_traceback(),'Short comment notification failed')
    notify_comment_mentions(row, mentions)
    return ok('Comment created.',_serialize_comments([row],user)[0])


def delete_comment(**kwargs):
    user=_user(); _rate('comment_delete',user=user,limit=60); cid=str(kwargs.get('comment_id') or ''); row=frappe.get_doc('AOS Short Comment',cid) if frappe.db.exists('AOS Short Comment',cid) else None
    if not row: raise ShortsNotFoundError('Comment unavailable.')
    if row.user!=user and not frappe.has_permission('AOS Short Comment','delete',doc=row,user=user): raise ShortsPermissionError()
    row.soft_delete(); return ok('Comment deleted.',{'comment_id':cid})


def list_comments(**kwargs):
    viewer=_user(required=False); user=None if viewer=='Guest' else viewer; _rate('comment_list',user=user,limit=180); sid=kwargs.get('short_id'); short=frappe.db.get_value('AOS Short',sid,['name','owner','lifecycle_status','processing_status','moderation_status','audience'],as_dict=True)
    if not short or not filter_viewable_rows([short], viewer=user): raise ShortsNotFoundError()
    limit=_limit(kwargs.get('limit')); cur=decode_cursor(kwargs.get('cursor')); params={'short':sid,'limit':limit+1}; clause=''
    if cur.get('created') and cur.get('id'): clause='AND (creation < %(created)s OR (creation=%(created)s AND name < %(id)s))'; params.update({'created':cur['created'],'id':cur['id']})
    rows=frappe.db.sql(f'''SELECT * FROM `tabAOS Short Comment` WHERE short=%(short)s AND status='active' AND parent_comment IS NULL {clause} ORDER BY creation DESC,name DESC LIMIT %(limit)s''',params,as_dict=True); more=len(rows)>limit; page=rows[:limit]; nxt=encode_cursor({'created':str(page[-1].creation),'id':page[-1].name}) if more and page else None
    return ok('Comments loaded.',{'items':_serialize_comments(page,user),'next_cursor':nxt})


def list_comment_replies(**kwargs):
    viewer=_user(required=False); user=None if viewer=='Guest' else viewer; _rate('comment_list',user=user,limit=180); cid=str(kwargs.get('comment_id') or '').strip(); root=frappe.db.get_value('AOS Short Comment',cid,['name','short','root_comment','status'],as_dict=True)
    if not root or root.status!='active': raise ShortsNotFoundError('Comment unavailable.')
    root_id=str(root.root_comment or root.name)
    root_row=frappe.db.get_value('AOS Short Comment',root_id,['name','short','status'],as_dict=True)
    if not root_row or root_row.status!='active': raise ShortsNotFoundError('Comment unavailable.')
    short=frappe.db.get_value('AOS Short',root_row.short,['name','owner','lifecycle_status','processing_status','moderation_status','audience'],as_dict=True)
    if not short or not filter_viewable_rows([short], viewer=user): raise ShortsNotFoundError()
    limit=_limit(kwargs.get('limit')); cur=decode_cursor(kwargs.get('cursor')); params={'short':root_row.short,'root':root_id,'limit':limit+1}; clause=''
    if cur.get('created') and cur.get('id'): clause='AND (creation > %(created)s OR (creation=%(created)s AND name > %(id)s))'; params.update({'created':cur['created'],'id':cur['id']})
    rows=frappe.db.sql(f'''SELECT * FROM `tabAOS Short Comment` WHERE short=%(short)s AND root_comment=%(root)s AND name<>%(root)s AND status='active' {clause} ORDER BY creation ASC,name ASC LIMIT %(limit)s''',params,as_dict=True); more=len(rows)>limit; page=rows[:limit]; nxt=encode_cursor({'created':str(page[-1].creation),'id':page[-1].name}) if more and page else None
    return ok('Comment replies loaded.',{'root_comment_id':root_id,'items':_serialize_comments(page,user),'next_cursor':nxt})


def _comment_reaction(comment_id, *, kind, add):
    from .comment_reactions import DISLIKE, LIKE, authorized_comment, delete_reaction, reaction_name

    user = _user()
    # Share one budget across all four actions, including existing clients.
    _rate("comment_like", user=user, limit=120)
    comment = authorized_comment(comment_id, user, lock=True)
    target, opposite = (LIKE, DISLIKE) if kind == "like" else (DISLIKE, LIKE)
    existing = reaction_name(target, comment_id, user)
    other = reaction_name(opposite, comment_id, user)
    changed = False
    if add:
        if other:
            delete_reaction(opposite, other, comment_id, user)
            changed = True
        if not existing:
            frappe.get_doc({"doctype": target, "comment": comment_id, "user": user}).insert(ignore_permissions=True)
            changed = True
    elif existing:
        delete_reaction(target, existing, comment_id, user)
        changed = True
    if kind == "like" and add and not existing:
        from .notification_policy import engagement_notifications_enabled
        if engagement_notifications_enabled() and comment.user != user:
            try:
                NotificationService.notify_comment_like(
                    user=comment.user, actor=user, short_id=comment.short, comment_id=comment_id,
                    is_reply=bool(comment.parent_comment),
                )
            except Exception:
                frappe.log_error(frappe.get_traceback(), "Short comment like notification failed")
    # Report the actual final state, including an untouched opposite reaction.
    liked = bool(reaction_name(LIKE, comment_id, user))
    disliked = bool(reaction_name(DISLIKE, comment_id, user))
    count = frappe.db.sql("SELECT like_count FROM `tabAOS Short Comment` WHERE name=%s FOR UPDATE", (comment_id,))[0][0]
    return ok("Comment reaction updated.", {
        "comment_id": comment_id, "liked": liked, "disliked": disliked,
        "changed": changed, "like_count": max(0, int(count or 0)),
    })


def like_comment(**kw):
    return _comment_reaction(str(kw.get("comment_id") or ""), kind="like", add=True)


def unlike_comment(**kw):
    return _comment_reaction(str(kw.get("comment_id") or ""), kind="like", add=False)


def dislike_comment(**kw):
    return _comment_reaction(str(kw.get("comment_id") or ""), kind="dislike", add=True)


def undislike_comment(**kw):
    return _comment_reaction(str(kw.get("comment_id") or ""), kind="dislike", add=False)


def list_comment_likes(**kwargs):
    from .comment_reactions import active_account, authorized_comment

    viewer = _user()
    _rate("comment_likes_list", user=viewer, limit=90)
    raw_limit = kwargs.get("limit")
    if raw_limit not in (None, "") and (
        type(raw_limit) is not int and not (isinstance(raw_limit, str) and raw_limit.isascii() and raw_limit.isdigit())
        or raw_limit in (0, "0")
    ):
        raise ShortsError("Invalid limit.")
    limit = _limit(raw_limit)
    comment_id = str(kwargs.get("comment_id") or "")
    comment = authorized_comment(comment_id, viewer)
    return ok("Comment likes loaded.", _list_likes_page(
        kwargs, viewer=viewer, viewer_account=active_account(viewer), target_id=comment_id,
        doctype="AOS Short Comment Like", target_field="comment", scope_prefix="comment_likes",
        like_count=comment.like_count, limit=limit,
    ))


def record_events(**kwargs):
    user = _user(required=False)
    _rate("events", user=None if user == "Guest" else user, limit=240)
    from .playback import ingest_events
    return ingest_events(events=kwargs.get("events"), session_id=kwargs.get("session_id"), viewer=user)


def record_share(**kwargs):
    viewer=_user(required=False); user=None if viewer=='Guest' else viewer; _rate('share',user=user,limit=180); sid=kwargs.get('short_id'); event_id=str(kwargs.get('event_id') or '').strip()[:128]
    if not event_id: raise ShortsError('event_id is required.',code='SHORTS_INVALID_REQUEST')
    short=frappe.db.get_value('AOS Short',sid,['name','owner','lifecycle_status','processing_status','moderation_status','audience'],as_dict=True)
    if not short or not can_view(short,viewer=user): raise ShortsNotFoundError()
    actor=user or f'guest:{hashlib.sha256(request_ip().encode()).hexdigest()[:32]}'
    key=hashlib.sha256(f'share|{sid}|{actor}|{event_id}'.encode()).hexdigest()
    created=_insert_short_event_once({'short':sid,'user':user,'session_id':'' if user else actor,'event_type':'share','source':str(kwargs.get('channel') or '')[:120]},key)
    if created: frappe.db.sql('UPDATE `tabAOS Short` SET share_count=COALESCE(share_count,0)+1,last_engagement_at=NOW() WHERE name=%s',(sid,))
    return ok('Share recorded.',{'short_id':sid})


def _sound_payload(rows,viewer=None):
    mids=[str(r.sound_media) for r in rows if r.sound_media]; urls=MediaService().get_public_url_map(mids); favorite=set()
    if viewer: favorite={str(x.sound) for x in frappe.get_all('AOS Sound Favorite',filters={'user':viewer,'sound':['in',[r.name for r in rows]]},fields=['sound'],limit=max(1,len(rows)))}
    return [{'id':r.name,'title':r.title,'artist':r.artist or '','source_type':r.source_type,'duration_seconds':float(r.duration_seconds or 0),'url':urls.get(str(r.sound_media)),'reuse_allowed':bool(int(r.reuse_allowed or 0)),'usage_count':int(r.usage_count or 0),'favorite_count':int(r.favorite_count or 0),'favorited':r.name in favorite} for r in rows]

def _sound_available_clause(alias='s'):
    return f"{alias}.status='active' AND {alias}.reuse_allowed=1 AND ({alias}.available_from IS NULL OR {alias}.available_from<=NOW()) AND ({alias}.available_until IS NULL OR {alias}.available_until>NOW())"

def list_sounds(**kwargs):
    viewer=_user(required=False); user=None if viewer=='Guest' else viewer; _rate('sound_list',user=user,limit=120); limit=_limit(kwargs.get('limit')); cur=decode_cursor(kwargs.get('cursor')); params={'limit':limit+1}; clause=''
    if cur.get('created') and cur.get('id'): clause='AND (creation < %(created)s OR (creation=%(created)s AND name < %(id)s))'; params.update({'created':cur['created'],'id':cur['id']})
    rows=frappe.db.sql(f'''SELECT * FROM `tabAOS Sound` s WHERE {_sound_available_clause()} {clause} ORDER BY creation DESC,name DESC LIMIT %(limit)s''',params,as_dict=True); more=len(rows)>limit; page=rows[:limit]; nxt=encode_cursor({'created':str(page[-1].creation),'id':page[-1].name}) if more and page else None
    return ok('Sounds loaded.',{'items':_sound_payload(page,user),'next_cursor':nxt})

def search_sounds(**kwargs):
    viewer=_user(required=False); user=None if viewer=='Guest' else viewer; _rate('sound_search',user=user,limit=120); q=str(kwargs.get('q') or '').strip()[:100]; limit=_limit(kwargs.get('limit')); cur=decode_cursor(kwargs.get('cursor'))
    if not q: return ok('Sound search complete.',{'items':[],'next_cursor':None})
    params={'q':f'%{q}%','limit':limit+1}; clause=''
    if cur.get('usage') is not None and cur.get('created') and cur.get('id'):
        clause='AND (COALESCE(usage_count,0) < %(usage)s OR (COALESCE(usage_count,0)=%(usage)s AND (creation < %(created)s OR (creation=%(created)s AND name < %(id)s))))'; params.update({'usage':int(cur['usage']),'created':cur['created'],'id':cur['id']})
    rows=frappe.db.sql(f'''SELECT * FROM `tabAOS Sound` s WHERE {_sound_available_clause()} AND (title LIKE %(q)s OR artist LIKE %(q)s) {clause} ORDER BY COALESCE(usage_count,0) DESC,creation DESC,name DESC LIMIT %(limit)s''',params,as_dict=True); more=len(rows)>limit; page=rows[:limit]; nxt=encode_cursor({'usage':int(page[-1].usage_count or 0),'created':str(page[-1].creation),'id':page[-1].name}) if more and page else None
    return ok('Sound search complete.',{'items':_sound_payload(page,user),'next_cursor':nxt})

def get_sound(**kwargs):
    viewer=_user(required=False); sid=kwargs.get('sound_id'); row=frappe.db.sql(f'''SELECT * FROM `tabAOS Sound` s WHERE s.name=%s AND {_sound_available_clause()} LIMIT 1''',(sid,),as_dict=True)
    if not row: raise ShortsNotFoundError('Sound unavailable.')
    return ok('Sound loaded.',_sound_payload(row,None if viewer=='Guest' else viewer)[0])

def _sound_fav(sid,add):
    user=_user(); _rate('sound_favorite',user=user,limit=120)
    if not frappe.db.exists('AOS Sound',{'name':sid,'status':'active'}): raise ShortsNotFoundError('Sound unavailable.')
    existing=frappe.db.get_value('AOS Sound Favorite',{'sound':sid,'user':user},'name'); changed=False
    if add and not existing:
        try: frappe.get_doc({'doctype':'AOS Sound Favorite','sound':sid,'user':user}).insert(ignore_permissions=True); changed=True
        except Exception:
            if not frappe.db.exists('AOS Sound Favorite',{'sound':sid,'user':user}): raise
    elif not add and existing: changed=_delete_once('AOS Sound Favorite',{'sound':sid,'user':user})
    return ok('Sound favorite updated.',{'sound_id':sid,'favorited':add,'changed':changed})
def favorite_sound(**kw): return _sound_fav(kw.get('sound_id'),True)
def unfavorite_sound(**kw): return _sound_fav(kw.get('sound_id'),False)

def my_favorite_sounds(**kwargs):
    user=_user(); limit=_limit(kwargs.get('limit')); cur=decode_cursor(kwargs.get('cursor')); params={'user':user,'limit':limit+1}; clause=''
    if cur.get('created') and cur.get('id'): clause='AND (f.creation < %(created)s OR (f.creation=%(created)s AND f.name < %(id)s))'; params.update({'created':cur['created'],'id':cur['id']})
    rows=frappe.db.sql(f'''SELECT s.*,f.creation AS favorite_at,f.name AS favorite_row FROM `tabAOS Sound Favorite` f INNER JOIN `tabAOS Sound` s ON s.name=f.sound WHERE f.user=%(user)s AND {_sound_available_clause('s')} {clause} ORDER BY f.creation DESC,f.name DESC LIMIT %(limit)s''',params,as_dict=True); more=len(rows)>limit; page=rows[:limit]; nxt=encode_cursor({'created':str(page[-1].favorite_at),'id':page[-1].favorite_row}) if more and page else None
    return ok('Favorite sounds loaded.',{'items':_sound_payload(page,user),'next_cursor':nxt})

def sound_shorts(**kwargs): return _relation_feed('sound',kwargs.get('sound_id'),kwargs)
def hashtag_shorts(**kwargs):
    tag=str(kwargs.get('hashtag') or '').strip().lstrip('#').casefold();
    if not _HASHTAG_RE.fullmatch(tag): raise ShortsError('Invalid hashtag.')
    return _relation_feed('hashtag',tag,kwargs)

def _relation_feed(kind, value, kwargs):
    viewer = _user(required=False)
    user = None if viewer == "Guest" else viewer
    _rate("relation_feed", user=user, limit=120)
    limit = _limit(kwargs.get("limit"))
    if kind not in {"sound", "hashtag"}:
        raise ValueError("Unknown Shorts relation")
    join = ("AOS Short Sound", "sound") if kind == "sound" else ("AOS Short Hashtag", "hashtag")

    def fetch(position, size):
        params = {"value": value, "limit": size}
        clause = ""
        if position.get("posted") and position.get("id"):
            clause = "AND (s.posted_on < %(posted)s OR (s.posted_on=%(posted)s AND s.name < %(id)s))"
            params.update(position)
        return frappe.db.sql(
            f"""SELECT s.*,s.posted_on AS posted,s.name AS id FROM `tabAOS Short` s
                INNER JOIN `tab{join[0]}` x ON x.short=s.name
                WHERE x.{join[1]}=%(value)s AND s.lifecycle_status='Published'
                  AND s.moderation_status IN ('Approved','Background Pending','Flagged','Error') AND s.processing_status IN ('Ready','Not Required')
                  {clause} ORDER BY s.posted_on DESC,s.name DESC LIMIT %(limit)s""",
            params, as_dict=True,
        )

    page = visible_page(fetch=fetch, limit=limit, viewer=user, order_fields=("posted", "id"),
                        cursor=decode_cursor(kwargs.get("cursor")), distributable=True)
    return ok("Shorts loaded.", page)


def _record_download_grant(*, short_id: str, user: str, idempotency_key: str) -> None:
    """Count an idempotent authorized URL grant, not a queued rendition job.

    A signed URL grant does not prove the recipient finished transferring the
    bytes; that distinction is intentional and documented in the API contract.
    """
    event_key = hashlib.sha256(
        f"download|{short_id}|{user}|{idempotency_key}".encode()
    ).hexdigest()
    created = _insert_short_event_once(
        {
            "short": short_id,
            "user": user,
            "session_id": "",
            "event_type": "download",
            "source": "download_grant",
        },
        event_key,
    )
    if created:
        frappe.db.sql(
            """UPDATE `tabAOS Short`
               SET download_count=COALESCE(download_count,0)+1,
                   last_engagement_at=NOW() WHERE name=%s""",
            (short_id,),
        )


def _download_pending_state(job):
    """Keep existing Processing envelope, expose durable state separately."""
    status = str(getattr(job, "status", "") or "")
    if status == "Retry Waiting":
        return "Retry Waiting"
    # A job may still say Processing even after dispatch exhaustion. Do not
    # claim that an encoder is active while recovery owns the outbox.
    if status in {"Queued", "Processing"}:
        outbox = frappe.db.get_value(
            "AOS Transactional Outbox",
            {"job_doctype": "AOS Video Processing Job", "job_name": job.name,
             "service_type": "video_processing"},
            ["status"], as_dict=True,
        )
        if outbox and outbox.status in {"Dead Letter", "Dispatch Uncertain", "Reconciliation Pending", "Manual Review"}:
            return "Recovery Pending"
        if outbox and outbox.status in {"Queued", "Failed"}:
            return "Queued"
    return status if status in {"Queued", "Processing"} else "Processing"


def download_short(**kwargs):
    user = _user()
    _rate("download", user=user, limit=30)
    short_id = kwargs.get("short_id")
    key = str(kwargs.get("idempotency_key") or "").strip()
    if not key or len(key) > 128:
        raise ShortsError("A valid idempotency_key is required.", code="SHORTS_INVALID_REQUEST")

    if not frappe.db.exists("AOS Short", short_id):
        raise ShortsPermissionError("Download is not allowed.")
    short = frappe.get_doc("AOS Short", short_id)
    if not can_download(short, viewer=user):
        raise ShortsPermissionError("Download is not allowed.")

    media_service = MediaService()
    if short.content_type == "Photo":
        photos = frappe.get_all(
            "AOS Short Photo", filters={"short": short_id},
            fields=["media"], order_by="position asc",
        )
        urls = [
            media_service.get_url(media_id=photo.media, user=user, expiry_minutes=10)
            for photo in photos
        ]
        _record_download_grant(short_id=short_id, user=user, idempotency_key=key)
        return ok("Photo download ready.", {"type": "photo", "status": "Ready", "urls": urls})

    def cached_url(candidate):
        if not candidate.download_media:
            return None
        try:
            return media_service.get_authorized_short_download_url(
                short_id=short_id, user=user, expiry_minutes=10,
            )
        except DownloadRenditionUnavailable:
            return None
        except MediaPermissionError as exc:
            raise ShortsPermissionError("Download is not allowed.") from exc
        except MediaStorageError as exc:
            raise ShortsError("Download storage is temporarily unavailable. Please retry.", code="STORAGE_UNAVAILABLE", http_status=503) from exc

    def grant(url):
        _record_download_grant(short_id=short_id, user=user, idempotency_key=key)
        return ok("Download ready.", {"type": "video", "status": "Ready", "url": url, "delivery": "attachment"})

    url = cached_url(short)
    if url:
        return grant(url)

    # Serialize regeneration with the callback and other download requests.
    # If a callback just installed a new rendition, return Processing for this
    # poll instead of creating redundant work from the earlier read snapshot.
    current = frappe.get_doc("AOS Short", short_id, for_update=True)
    if not can_download(current, viewer=user):
        raise ShortsPermissionError("Download is not allowed.")
    if current.download_media != short.download_media:
        # The client will read the newly committed pointer on its next request.
        job_rows = frappe.db.sql(
            """SELECT name FROM `tabAOS Video Processing Job`
                WHERE short=%s AND operation='Download'
                ORDER BY generation DESC LIMIT 1 FOR UPDATE""",
            (short_id,), as_dict=True,
        )
        if job_rows:
            return ok("Download rendition finalizing.", {"type": "video", "status": "Processing", "processing_job_id": job_rows[0].name, "processing_state": "Finalizing"})
        raise ShortsConflictError("Download rendition changed. Please retry.")
    if not current.playback_media:
        raise ShortsConflictError("Source video is not available for download.", code="SHORTS_MEDIA_MISSING")
    # A queued rendition is not a download grant. Keep the old pointer until
    # the replacement callback atomically attaches a verified new object.
    from .processing import enqueue_processing_job
    job = enqueue_processing_job(
        short=current, operation="Download", idempotency_key=key,
    )
    return ok(
        "Download rendition queued.",
        {"type": "video", "status": "Processing", "processing_job_id": job.name,
         "processing_state": _download_pending_state(job)},
    )


def _reuse_draft(source_id,raw_media,caption,reuse_type,start=0,end=0,*,layout=None,source_framing=None,creator_framing=None):
    user=_user(); source=frappe.get_doc('AOS Short',source_id) if frappe.db.exists('AOS Short',source_id) else None
    if not source or not can_reuse(source,viewer=user,reuse_type=reuse_type): raise ShortsPermissionError('Source Short cannot be reused.')
    if reuse_type==REUSE_SEGMENT:
        try: start=int(start or 0); end=int(end or 0)
        except Exception: raise ShortsError('Invalid source segment.')
        if start<0 or end<=start or end-start>60000 or (source.duration_seconds and end>int(float(source.duration_seconds)*1000)): raise ShortsError('Invalid source segment.')
    try: options=composition_options(reuse_type,layout,source_framing,creator_framing)
    except ValueError as exc: raise ShortsError(str(exc)) from exc
    doc=frappe.get_doc({'doctype':'AOS Short','content_type':'Video','lifecycle_status':'Draft','processing_status':'Queued','moderation_status':'Draft','caption':_normalize_caption(caption),'audience':'everyone','allow_comments':1,'allow_downloads':0,'allow_reuse':1,'allow_side_by_side':1,'allow_segment_reuse':1,'source_short':source.name,'reuse_type':reuse_type,'source_start_ms':start,'source_end_ms':end,**options}); doc.insert(ignore_permissions=True); _attach_video(doc,user,str(raw_media or '').strip()); doc.save(ignore_permissions=True)
    return ok('Reuse draft created.',serialize_owner_short(doc,viewer=user))
def create_side_by_side_draft(**kw): return _reuse_draft(kw.get('source_short_id'),kw.get('raw_video_media'),kw.get('caption'),REUSE_SIDE_BY_SIDE,layout=kw.get('composition_layout'),source_framing=kw.get('source_framing'),creator_framing=kw.get('creator_framing'))
def create_segment_reuse_draft(**kw): return _reuse_draft(kw.get('source_short_id'),kw.get('raw_video_media'),kw.get('caption'),REUSE_SEGMENT,kw.get('source_start_ms'),kw.get('source_end_ms'),layout=kw.get('composition_layout'),source_framing=kw.get('source_framing'),creator_framing=kw.get('creator_framing'))


def get_short_metrics(**kwargs):
    user = _user()
    doc = _owned_short(kwargs.get("short_id"), user)
    from aos.services.analytics_service import AnalyticsService
    return ok("Short metrics loaded.", {
        "short_id": doc.name,
        **AnalyticsService.fresh_playback_metrics(doc.name),
        "likes": frappe.db.count("AOS Short Like", {"short": doc.name}),
        "comments": frappe.db.count("AOS Short Comment", {"short": doc.name, "status": "active"}),
        "saves": frappe.db.count("AOS Short Save", {"short": doc.name}),
        "reposts": frappe.db.count("AOS Short Repost", {"short": doc.name}),
        "shares": AnalyticsService._total_event_count(doc.name, "share"),
        "downloads": AnalyticsService._total_event_count(doc.name, "download"),
        "consistency": "durable",
    })
