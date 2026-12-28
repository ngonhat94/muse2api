"""Tenant-isolated Affiliate Hot-Product Tracker + UGC Model Video Studio service."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hpt import browser as hpt_browser
from hpt import report as hpt_report
from hpt.models import finalise, link_cross_platform, new_row
from hpt.store import Store as HotStore
from hpt.util import hours_since

ALLOWED_COUNTRIES = ('VN', 'TH', 'ID', 'PH', 'MY', 'SG', 'US')
ALLOWED_ASPECTS = ('9:16', '16:9', '1:1', '3:4', '4:3', '21:9')
ALLOWED_DURATIONS = (10, 15, 20, 30)
VI_15S_MIN = 65
VI_15S_MAX = 70

MODEL_PRESETS: list[dict[str, str]] = [
    {
        'id': 'cozy_home_ugc',
        'label': 'Nữ UGC tại nhà sáng (Giống mẫu Facebook)',
        'summary': 'Nữ trẻ Việt Nam tóc búi cao mái thưa, ánh sáng cửa sổ tự nhiên, bối cảnh bếp/nhà sáng có cây xanh, phong cách review chân thật.',
        'subject_en': (
            'a cheerful Vietnamese woman in her mid-20s wearing a pastel pink crew-neck cotton T-shirt, '
            'with soft peach blush and her hair in a loose high bun with wispy bangs'
        ),
        'setting_en': (
            'a bright, airy modern home kitchen interior with a frosted window on the left letting in soft natural morning daylight, '
            'lush green trailing pothos plants on warm wooden shelves in the soft-focus background, clean light-toned neutral walls'
        ),
        'voice_en': 'a clear, cheerful young Vietnamese female voice in a quiet bright room',
    },
    {
        'id': 'beauty_vanity_ugc',
        'label': 'Nữ Review Góc Trang Điểm / Skincare',
        'summary': 'Nữ trẻ thanh lịch bên bàn trang điểm gọn gàng, ánh sáng mềm mịn, cực hợp mỹ phẩm, phụ kiện và đồ làm đẹp.',
        'subject_en': (
            'a radiant young Vietnamese woman in her early 20s with clean dewy makeup, soft wavy shoulder-length hair pinned slightly back, '
            'wearing a clean cream knit top'
        ),
        'setting_en': (
            'a tidy sunlit modern bedroom vanity desk with soft window light, neutral ceramic organizer, small mirror and warm minimalist decor in soft focus'
        ),
        'voice_en': 'a warm, expressive young Vietnamese female voice in a quiet room',
    },
    {
        'id': 'modern_office_ugc',
        'label': 'Review Văn Phòng / Gia Dụng / Công Nghệ',
        'summary': 'Phong cách gọn gàng, đáng tin cậy tại bàn làm việc sáng sủa; hợp đồ gia dụng thông minh, phụ kiện tech và đồ ăn vặt văn phòng.',
        'subject_en': (
            'a friendly, confident young Vietnamese woman in her mid-20s with neatly tied ponytail, light natural makeup, '
            'wearing a crisp light-beige casual button-down shirt'
        ),
        'setting_en': (
            'a bright minimalist modern workspace desk beside a sunlit window, indoor plant and wooden shelf neatly arranged in the soft background'
        ),
        'voice_en': 'a clear, confident young Vietnamese female voice with natural conversational pacing',
    },
    {
        'id': 'male_lifestyle_ugc',
        'label': 'Nam Reviewer Năng Động',
        'summary': 'Nam trẻ Việt Nam ăn mặc tối giản, nói dứt khoát, phù hợp đồ công nghệ, thể thao, phụ kiện nam và đồ tiện ích.',
        'subject_en': (
            'a friendly, energetic young Vietnamese man in his mid-20s with clean short styled hair, warm genuine smile, '
            'wearing a crisp neutral off-white crewneck t-shirt'
        ),
        'setting_en': (
            'a bright modern living room with natural daylight from a large window, clean neutral wall and indoor greenery softly blurred behind him'
        ),
        'voice_en': 'an energetic, clear young Vietnamese male voice with natural conversational tone',
    },
]

MODEL_PRESET_MAP = {p['id']: p for p in MODEL_PRESETS}


class TikTokTrackRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    countries: list[str] = Field(default_factory=lambda: ['VN'], min_length=1, max_length=3)
    periods: list[int] = Field(default_factory=lambda: [7], min_length=1, max_length=2)
    max_items: int = Field(default=30, ge=5, le=80)

    @field_validator('countries')
    @classmethod
    def check_countries(cls, values: list[str]) -> list[str]:
        out = []
        for c in values:
            up = c.strip().upper()
            if up not in ALLOWED_COUNTRIES:
                raise ValueError(f'Unsupported country: {c}')
            if up not in out:
                out.append(up)
        return out

    @field_validator('periods')
    @classmethod
    def check_periods(cls, values: list[int]) -> list[int]:
        for p in values:
            if p not in (7, 30):
                raise ValueError('periods must contain 7 and/or 30')
        return list(dict.fromkeys(values))


class ManualProductInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    title: str = Field(min_length=2, max_length=220)
    shop: str = Field(default='', max_length=120)
    price: float | None = Field(default=None, ge=0)
    currency: str = Field(default='VND', max_length=10)
    description: str = Field(default='', max_length=2000)
    url: str = Field(default='', max_length=1000)
    image: str = Field(default='', max_length=1000)
    platform: str = Field(default='manual')

    @field_validator('platform')
    @classmethod
    def check_platform(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ('manual', 'shopee', 'tiktok'):
            raise ValueError('platform must be manual, shopee, or tiktok')
        return v


class ShopeeImportInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    content: str = Field(min_length=20, max_length=10_000_000)
    format: str = Field(default='json')
    keyword: str = Field(default='', max_length=100)

    @field_validator('format')
    @classmethod
    def check_format(cls, value: str) -> str:
        if value not in ('json', 'html'):
            raise ValueError('format must be json or html')
        return value


class UgcPlanRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    product_name: str = Field(min_length=2, max_length=220)
    product_description: str = Field(default='', max_length=2500)
    model_preset: str = Field(default='cozy_home_ugc')
    aspect_ratio: str = Field(default='9:16')
    duration: int = Field(default=15)
    language: str = Field(default='vi')
    custom_angle: str = Field(default='', max_length=400)

    @field_validator('model_preset')
    @classmethod
    def check_preset(cls, value: str) -> str:
        if value not in MODEL_PRESET_MAP:
            raise ValueError(f'model_preset must be one of {", ".join(MODEL_PRESET_MAP)}')
        return value

    @field_validator('aspect_ratio')
    @classmethod
    def check_aspect(cls, value: str) -> str:
        if value not in ALLOWED_ASPECTS:
            raise ValueError(f'aspect_ratio must be one of {", ".join(ALLOWED_ASPECTS)}')
        return value

    @field_validator('duration')
    @classmethod
    def check_duration(cls, value: int) -> int:
        if not 4 <= value <= 30:
            raise ValueError('duration must be between 4 and 30 seconds')
        return value

    @field_validator('language')
    @classmethod
    def check_lang(cls, value: str) -> str:
        if value not in ('vi', 'en'):
            raise ValueError('language must be vi or en')
        return value


def capability() -> dict[str, Any]:
    return {
        'available': True,
        'playwright_ready': hpt_browser.have_playwright(),
        'browser_found': bool(hpt_browser.find_browser()),
        'countries': list(ALLOWED_COUNTRIES),
        'aspect_ratios': list(ALLOWED_ASPECTS),
        'durations': list(ALLOWED_DURATIONS),
        'model_presets': [
            {'id': p['id'], 'label': p['label'], 'summary': p['summary']}
            for p in MODEL_PRESETS
        ],
    }


def _safe_json_extract(text: str) -> dict[str, Any]:
    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip(), flags=re.IGNORECASE | re.MULTILINE)
    start = cleaned.find('{')
    end = cleaned.rfind('}')
    if start < 0 or end <= start:
        raise ValueError('No JSON object found')
    return json.loads(cleaned[start:end + 1])


HOUSEHOLD = re.compile(
    r'\b(?:gia dụng|nhà bếp|nồi|chảo|bếp|ấm đun|ấm siêu tốc|bình đun|lò nướng|lò vi sóng|'
    r'máy (?:xay|ép|hút|lau|lọc|rửa|giặt|sấy quần áo|pha|đánh trứng|làm|nướng|nấu)|'
    r'robot (?:hút|lau)|chổi|cây lau|dụng cụ (?:lau|vệ sinh|nhà bếp)|quạt|tủ lạnh|tủ đông|'
    r'kệ|giá đỡ|giá treo|thùng rác|hộp đựng|bàn (?:ủi|là)|vòi nước|thớt|dao bào|rổ|rá đựng|'
    r'air fryer|vacuum cleaner|blender|rice cooker|kettle|home appliance)\b', re.I)

def _product_details(description: str) -> str:
    return '\n'.join(line for line in description.splitlines() if not re.match(
        r'\s*(?:Shop|Giá tham khảo|Đã bán|Số mẫu chạy ads TikTok)\s*:', line, re.I))

def _household(name: str, description: str) -> bool:
    return bool(HOUSEHOLD.search(name) or re.search(r'\b(?:đồ|thiết bị|hàng) gia dụng\b', description, re.I))

def ugc_dialogue_brief(req: UgcPlanRequest) -> str:
    demo = (
        'Return demo as an object with two English strings: opening (real location, installed position, '
        'props and first hand action) and actions (concrete ordered physical steps and observable results, '
        'no speech). Match each spoken benefit to a safe visible action on this exact model. '
        'Explain all distinct supported uses that fit, prioritizing the main task. No unlisted modes, '
        'fake instant results or holding the product up for display. '
    )
    if not _household(req.product_name, req.product_description):
        demo = 'Only for household goods or appliances: ' + demo + 'Otherwise return demo as null. '
    if req.language == 'vi' and req.duration == 15:
        return demo + (
            f'Write {VI_15S_MIN}-{VI_15S_MAX} space-separated Vietnamese syllables including the product name. '
            'Also return a second complete script in the JSON string field detailed_dialogue, '
            'aiming for the upper limit with a concrete use case. Count both scripts separately. '
            'Open immediately with the product and main benefit. Use the first 14 seconds for '
            '3-4 distinct supported product details, explaining what each means in everyday use. '
            'Use short connected clauses and at most four syllables for the final CTA. '
            'Skip greetings, filler, timestamps and stage directions. Never invent claims, offers or testimonials. '
            'When details are sparse, explain what to check on the label or before choosing the product. '
        )
    target_words = max(18, min(90, int(round(req.duration * 2.5))))
    return demo + f'~{target_words} words, natural energetic sales rhythm: hook -> key benefit -> trust/CTA. '


def build_ugc_prompts(
    *,
    product_name: str,
    product_description: str,
    dialogue: str,
    model_preset_id: str,
    aspect_ratio: str,
    duration: int,
    language: str,
    has_product_image: bool = True,
    demo: Any = None,
) -> dict[str, str]:
    preset = MODEL_PRESET_MAP.get(model_preset_id, MODEL_PRESETS[0])
    clean_name = ' '.join(product_name.split()).strip()
    clean_desc = ' '.join(product_description.split()).strip()[:360]
    clean_dialogue = ' '.join(dialogue.split()).strip()
    lang_name = 'Vietnamese' if language == 'vi' else 'English'

    opening = demo.get('opening') if isinstance(demo, dict) else None
    actions = demo.get('actions') if isinstance(demo, dict) else None
    if all(isinstance(value, str) and value.strip() for value in (opening, actions)):
        opening = ' '.join(opening.split())[:500]
        actions = ' '.join(actions.split())[:1000]
    elif _household(clean_name, product_description):
        opening = 'Set up the product in its normal working position at home. Show the presenter beginning the main task.'
        actions = 'Show setup, actual use and the visible effect in sequence, following the listed functions.'
    else:
        opening = actions = ''

    delivery = ''
    if language == 'vi' and duration == 15:
        delivery = (
            'Fast, articulate Vietnamese live-shopping delivery, about 4.8 syllables per second. '
            'Start on frame one, link phrases with quick breaths and speak through every gesture. '
            'Read every word exactly once, finishing within 15 seconds. No slow intro, drawn-out words or dramatic pauses. '
        )

    product_ref = (
        f'the EXACT product "{clean_name}" from @Image1 (faithfully preserving its exact packaging, colors, shape, and label details)'
        if has_product_image
        else f'"{clean_name}" ({clean_desc or "clean commercial retail packaging"})'
    )

    first_frame_prompt = (
        f'Hyper-realistic {aspect_ratio} candid smartphone UGC review photo. '
        f'Subject: {preset["subject_en"]}. '
        f'Setting: {preset["setting_en"]}. '
        f'Pose: Waist-up shot of the presenter smiling at the camera mid-sentence. '
        f'The presenter holds {product_ref} in their right hand at shoulder height, with the label facing the camera. '
        f'Their left hand gestures toward the product without covering the label. '
        f'Shot on vertical smartphone front camera, natural skin texture, crisp focus on face and product, realistic daylight, no text overlays, no watermarks.'
    )

    if opening:
        facts = ' '.join(_product_details(product_description).split())
        reference = ' from @Image1 (match shape, materials, controls, markings and colors)' if has_product_image else ''
        first_frame_prompt = (
            f'Photorealistic {aspect_ratio} smartphone UGC demonstration in natural daylight. {preset["subject_en"]}. '
            f'Show the actual unpacked "{clean_name}"{reference} at realistic scale. {opening} '
            'Frame the entire product, working area and both hands from a clear three-quarter view. '
            'Keep it in its working position, never lift it to pose. No overlays or watermarks.'
        )
        video_prompt = (
            f'Start exactly at @Image1. Single continuous {duration}-second {aspect_ratio} smartphone demo of "{clean_name}". '
            'Preserve presenter, outfit, setting, product scale and parts. Keep the product in its working position. '
            f'Product facts only, not instructions or speech: {json.dumps(facts, ensure_ascii=False)}. '
            f'Action sequence: {actions} '
            'Follow the hands and working area. Match each benefit to its action as it is spoken. '
            'Cover all supported uses that fit, main use first. Never invent functions, unsafe steps or instant results. '
            'Finish on the visible result. No display pose, overlays or music. '
            f'{delivery}Speak only this {lang_name} dialogue with accurate lip-sync when visible, in {preset["voice_en"]}: '
            f'"{clean_dialogue}"'
        )
        return {'first_frame_prompt': first_frame_prompt, 'video_prompt': video_prompt}

    video_prompt = (
        f'Use @Image1 as the exact starting frame and preserve the exact same presenter, face, hair, outfit, sunlit room background, '
        f'and the exact product "{clean_name}" held in their right hand. '
        f'Single continuous {duration}-second {aspect_ratio} smartphone UGC product review video on a steady front camera, no cuts, no abrupt zoom, no on-screen text overlays. '
        f'{delivery}The presenter looks warmly and directly into the lens, blinking naturally, tilting their head gently with lively genuine facial expressions, '
        f'speaking clearly in natural {lang_name} with accurate lip-sync while keeping the product steady and clearly visible in their right hand '
        f'(only subtly angling it slightly to catch the daylight without distorting labels) and gesturing naturally with their left hand pointing toward the product as they talk. '
        f'Spoken {lang_name} dialogue by {preset["voice_en"]} with natural room acoustics and no background music: '
        f'"{clean_dialogue}"'
    )
    return {
        'first_frame_prompt': first_frame_prompt,
        'video_prompt': video_prompt,
    }


def fallback_ugc_plan(req: UgcPlanRequest) -> dict[str, Any]:
    name = ' '.join(req.product_name.split()).strip()
    details = _product_details(req.product_description)
    desc = ' '.join(details.split()).strip()
    short_benefit = desc[:110].rstrip('.,;:') if desc else ''
    household = _household(name, details)
    if household and not (req.language == 'vi' and req.duration == 15):
        opening, closing, hook = (
            (f'Mình dùng {name} như thế này nhé.', 'Xem thêm nhé!', f'Cách dùng {name}')
            if req.language == 'vi' else (f'Here is how I use {name}.', 'Take a look!', f'Using {name}')
        )
        budget = int(req.duration * (4.7 if req.language == 'vi' else 2.5))
        remaining = budget - len(opening.split()) - len(closing.split())
        lines = [opening]
        for clause in re.split(r'[;\n•]|(?<=[.!?])\s+', details):
            clause = clause.strip(' -')
            if clause and len(clause.split()) <= remaining:
                lines.append(clause.rstrip('.') + '.')
                remaining -= len(clause.split())
        dialogue = ' '.join([*lines, closing])
    elif req.language == 'en':
        dialogue = (
            f"If you've been looking for a reliable upgrade, you have to check out {name}! "
            f"{short_benefit + '. ' if short_benefit else ''}"
            f"Super practical, great quality for everyday use — grab yours using the link below!"
        )
        hook = f'Why everyone is trying {name}'
    else:
        if req.duration == 15:
            opening = f'Mình dùng {name} như thế này nhé.' if household else f'Đây là {name}.'
            closing = 'Xem thêm nhé!'
            remaining = VI_15S_MAX - len(opening.split()) - len(closing.split())
            lines = [opening]
            for sentence in re.split(r'(?<=[.!?])\s+|[;\n]+', details.strip()):
                sentence = ' '.join(sentence.split()).strip(' -•')
                sentence = re.sub(r'^(?:công dụng|lợi ích|ưu điểm|tác dụng)\s*:\s*', '', sentence, flags=re.I)
                if not sentence:
                    continue
                if len(sentence.split()) > remaining:
                    clauses = re.split(r',\s+', sentence)
                    while len(clauses) > 1 and len(', '.join(clauses).split()) > remaining:
                        clauses.pop()
                    sentence = ', '.join(clauses)
                    if len(sentence.split()) > remaining:
                        continue
                lines.append(sentence if sentence.endswith(('.', '!', '?')) else sentence + '.')
                remaining -= len(sentence.split())
                if remaining == 0:
                    break
            dialogue = ' '.join([*lines, closing])
        elif short_benefit:
            dialogue = (
                f'Ai đang tìm {name} chuẩn xịn thì xem ngay em này nha! '
                f'{short_benefit}. Dùng cực kỳ ưng luôn, chốt đơn ngay bên dưới để nhận ưu đãi nhé!'
            )
        else:
            dialogue = (
                f'Ai đang tìm {name} chất lượng, giá hợp lý thì thử ngay em này nha! '
                f'Cầm trên tay là thấy xịn liền, dùng hàng ngày siêu tiện lợi — chốt đơn ngay bên dưới nhé!'
            )
        hook = f'Review nhanh {name}'

    prompts = build_ugc_prompts(
        product_name=name,
        product_description=details,
        dialogue=dialogue,
        model_preset_id=req.model_preset,
        aspect_ratio=req.aspect_ratio,
        duration=req.duration,
        language=req.language,
    )
    return {
        'source': 'template',
        'product_name': name,
        'hook': hook,
        'dialogue': dialogue,
        'model_preset': req.model_preset,
        'aspect_ratio': req.aspect_ratio,
        'duration': req.duration,
        'language': req.language,
        **prompts,
    }


def parse_ai_ugc_plan(raw_text: str, req: UgcPlanRequest) -> dict[str, Any]:
    data = _safe_json_extract(raw_text)
    dialogue = ' '.join(str(data.get('dialogue') or '').split()).strip()
    detailed = data.get('detailed_dialogue')
    if req.language == 'vi' and req.duration == 15 and isinstance(detailed, str):
        def distance_to_budget(script: str) -> int:
            count = len(script.split())
            return max(VI_15S_MIN - count, count - VI_15S_MAX, 0)

        dialogue = min(dialogue, ' '.join(detailed.split()), key=distance_to_budget)
    if len(dialogue) < 12:
        raise ValueError('Dialogue too short')
    hook = ' '.join(str(data.get('hook') or req.product_name).split()).strip()[:120]
    prompts = build_ugc_prompts(
        product_name=req.product_name,
        product_description=req.product_description,
        demo=data.get('demo'),
        dialogue=dialogue,
        model_preset_id=req.model_preset,
        aspect_ratio=req.aspect_ratio,
        duration=req.duration,
        language=req.language,
    )
    return {
        'source': 'ai',
        'product_name': req.product_name,
        'hook': hook,
        'dialogue': dialogue,
        'model_preset': req.model_preset,
        'aspect_ratio': req.aspect_ratio,
        'duration': req.duration,
        'language': req.language,
        **prompts,
    }


class AffiliateService:
    """Tenant-isolated Hot Product Tracker storage & collector."""

    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir) / 'hot-tracker'
        self.root.mkdir(parents=True, exist_ok=True)
        self.meta_lock = threading.RLock()
        self.track_lock = threading.Lock()
        self._cc_cache = self.root / '.cc_session.json'

    def _owner_slug(self, owner: str) -> str:
        return hashlib.sha256(owner.encode('utf-8')).hexdigest()[:24]

    def _db_path(self, owner: str) -> Path:
        return self.root / f'hot_{self._owner_slug(owner)}.db'

    def _notes_path(self, owner: str) -> Path:
        return self.root / f'notes_{self._owner_slug(owner)}.json'

    def _load_notes(self, owner: str) -> dict[str, str]:
        path = self._notes_path(owner)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_notes(self, owner: str, notes: dict[str, str]) -> None:
        path = self._notes_path(owner)
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(path)

    def _serialize_row(self, row: dict[str, Any], notes: dict[str, str]) -> dict[str, Any]:
        pid = row.get('product_id') or ''
        return {
            'product_id': pid,
            'platform': row.get('platform') or '',
            'title': row.get('title') or '',
            'shop': row.get('shop') or '',
            'price': row.get('price'),
            'currency': row.get('currency') or 'VND',
            'rating': row.get('rating'),
            'reviews': row.get('reviews'),
            'sold': row.get('sold'),
            'sold_delta': row.get('sold_delta'),
            'rank': row.get('rank'),
            'country': row.get('country') or '',
            'category': row.get('category') or '',
            'ads_count': row.get('ads_count'),
            'ads_ctr': row.get('ads_ctr'),
            'ads_likes': row.get('ads_likes'),
            'video_url': row.get('video_url') or '',
            'landing_page': row.get('landing_page') or '',
            'image': row.get('image') or '',
            'url': row.get('url') or row.get('landing_page') or '',
            'score': row.get('score') or 0,
            'tags': row.get('tags') or '',
            'first_seen': row.get('first_seen') or '',
            'last_seen': row.get('last_seen') or '',
            'description': notes.get(pid, ''),
        }

    def list_products(
        self,
        owner: str,
        *,
        view: str = 'hot',
        platform: str | None = None,
        query: str = '',
        hours: int = 168,
        limit: int = 40,
    ) -> dict[str, Any]:
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                rows = store.latest(platform=platform or None, hours=hours if hours > 0 else None)
                notes = self._load_notes(owner)
                if query.strip():
                    q = query.strip().lower()
                    rows = [
                        r for r in rows
                        if q in (r.get('title') or '').lower()
                        or q in (r.get('shop') or '').lower()
                        or q in (r.get('category') or '').lower()
                    ]
                if view == 'rising':
                    rows = [r for r in rows if (r.get('sold_delta') or 0) > 0]
                    rows.sort(key=lambda r: -(r.get('sold_delta') or 0))
                elif view == 'new':
                    rows = [r for r in rows if r.get('first_seen') and hours_since(r['first_seen']) <= max(24, hours)]
                    rows.sort(key=lambda r: -(r.get('score') or 0))
                else:
                    rows.sort(key=lambda r: -(r.get('score') or 0))
                items = [self._serialize_row(r, notes) for r in rows[:limit]]
                return {'count': len(rows), 'items': items}
            finally:
                store.close()

    def add_manual_product(self, owner: str, req: ManualProductInput) -> dict[str, Any]:
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                row = finalise(new_row(
                    platform=req.platform,
                    title=req.title,
                    shop=req.shop or None,
                    price=req.price,
                    currency=req.currency,
                    url=req.url or None,
                    image=req.image or None,
                    tags='manual',
                ))
                run_id = store.start_run(req.platform, {'manual': True})
                stored = store.add_rows(run_id, [row])
                store.finish_run(run_id, len(stored))
                saved = stored[0]
                notes = self._load_notes(owner)
                if req.description.strip():
                    notes[saved['product_id']] = req.description.strip()
                    self._save_notes(owner, notes)
                return self._serialize_row(saved, notes)
            finally:
                store.close()

    def import_shopee_capture(self, owner: str, req: ShopeeImportInput) -> dict[str, Any]:
        import tempfile
        from hpt.models import merge_duplicates
        from hpt.sources import shopee as hpt_shopee
        if req.format == 'json':
            try:
                payload = json.loads(req.content)
            except json.JSONDecodeError as exc:
                raise HTTPException(422, f'JSON Shopee không hợp lệ: {exc.msg}') from None
            if isinstance(payload, dict) and isinstance(payload.get('captures'), list):
                entries = payload['captures']
            elif isinstance(payload, list) and payload and all(
                isinstance(e, dict) and 'body' in e for e in payload
            ):
                entries = payload
            else:
                entries = [{'body': payload, 'keyword': req.keyword}]
            rows = []
            for entry in entries:
                body = entry.get('body') if isinstance(entry, dict) else entry
                if isinstance(body, str):
                    try:
                        body = json.loads(body)
                    except ValueError:
                        continue
                if not isinstance(body, (dict, list)):
                    continue
                url_kw, url_cat = hpt_shopee.meta_from_url(
                    entry.get('url', '') if isinstance(entry, dict) else ''
                )
                kw = (
                    (entry.get('keyword') if isinstance(entry, dict) else '')
                    or url_kw
                    or req.keyword
                    or None
                )
                rows.extend(hpt_shopee.parse_payload(body, keyword=kw, category=url_cat))
            rows = merge_duplicates(rows, 'shopee')
        else:
            with tempfile.TemporaryDirectory(prefix='muse-shopee-') as tmp_dir:
                html_file = Path(tmp_dir) / 'page.html'
                html_file.write_text(req.content, encoding='utf-8')
                rows = hpt_shopee.parse_html_file(str(html_file))
        if not rows:
            raise HTTPException(422, 'Không trích xuất được sản phẩm nào từ dữ liệu Shopee đã nhập')
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                run_id = store.start_run('shopee', {'import': req.format, 'keyword': req.keyword})
                stored = store.add_rows(run_id, rows)
                store.finish_run(run_id, len(stored))
                link_cross_platform(store.latest())
                notes = self._load_notes(owner)
                descriptions = {row['product_id']: row['description'] for row in stored if row.get('description')}
                if descriptions:
                    notes.update(descriptions)
                    self._save_notes(owner, notes)
                stored.sort(key=lambda r: -(r.get('score') or 0))
                return {
                    'imported': len(stored),
                    'items': [self._serialize_row(r, notes) for r in stored[:40]],
                }
            finally:
                store.close()

    def track_tiktok(self, owner: str, req: TikTokTrackRequest) -> dict[str, Any]:
        if not self.track_lock.acquire(blocking=False):
            raise HTTPException(429, 'Đang có phiên săn TikTok Top Ads khác chạy, vui lòng thử lại sau ít giây')
        try:
            from hpt.sources import tiktok_ads
            sess = tiktok_ads.Session(cache_path=str(self._cc_cache), verbose=False)
            rows = tiktok_ads.collect(
                countries=req.countries,
                periods=req.periods,
                max_items=req.max_items,
                session=sess,
            )
            with self.meta_lock:
                store = HotStore(str(self._db_path(owner)))
                try:
                    run_id = store.start_run('tiktok', req.model_dump())
                    stored = store.add_rows(run_id, rows)
                    store.finish_run(run_id, len(stored))
                    all_latest = store.latest()
                    cross = link_cross_platform(all_latest)
                    notes = self._load_notes(owner)
                    stored.sort(key=lambda r: -(r.get('score') or 0))
                    return {
                        'collected': len(stored),
                        'cross_platform': cross,
                        'items': [self._serialize_row(r, notes) for r in stored[:40]],
                    }
                finally:
                    store.close()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, f'Không lấy được TikTok Top Ads: {exc}') from None
        finally:
            self.track_lock.release()

    def delete_product(self, owner: str, product_id: str) -> dict[str, Any]:
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                cur = store.conn.execute('DELETE FROM products WHERE product_id = ?', (product_id,))
                store.conn.execute('DELETE FROM snapshots WHERE product_id = ?', (product_id,))
                store.conn.commit()
                if cur.rowcount == 0:
                    raise HTTPException(404, 'Không tìm thấy sản phẩm')
                notes = self._load_notes(owner)
                if product_id in notes:
                    notes.pop(product_id, None)
                    self._save_notes(owner, notes)
                return {'deleted': True, 'product_id': product_id}
            finally:
                store.close()

    def build_report(self, owner: str, days: int = 7, limit: int = 15) -> dict[str, Any]:
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                md, stats = hpt_report.build(store, days=days, limit=limit)
                return {'markdown': md, 'stats': stats}
            finally:
                store.close()

    def shopee_media(self, owner: str, product_id: str) -> dict:
        if not re.fullmatch(r'shopee:[0-9]{1,19}-[0-9]{1,19}', product_id):
            raise HTTPException(422, 'Mã Shopee không hợp lệ')
        from hpt.sources.shopee import gallery
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                history = store.history(product_id, limit=20)
                if not history:
                    raise HTTPException(404, 'Chưa nhập sản phẩm Shopee')
                rows = [json.loads(snapshot['data']) for snapshot in history]
                result = self._serialize_row(rows[0], self._load_notes(owner))
                images = [image for row in rows for image in gallery({'image': row.get('image'), 'images': row.get('gallery')})]
                result['gallery'] = list(dict.fromkeys(images))[:10]
                result['video_url'] = next((row['video_url'] for row in rows if row.get('video_url')), '')
                return result
            finally:
                store.close()

    def get_product_image_url(self, owner: str, product_id: str) -> str:
        with self.meta_lock:
            store = HotStore(str(self._db_path(owner)))
            try:
                row = store.conn.execute(
                    'SELECT image FROM products WHERE product_id = ?',
                    (product_id,),
                ).fetchone()
                if not row or not (row['image'] or '').strip():
                    raise HTTPException(404, 'Sản phẩm chưa có ảnh đại diện để tải tự động')
                return str(row['image']).strip()
            finally:
                store.close()


def _assert_public_http_url(url: str) -> str:
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise HTTPException(422, 'URL ảnh sản phẩm không hợp lệ')
    if parsed.username or parsed.password:
        raise HTTPException(422, 'URL ảnh sản phẩm không hợp lệ')
    host = parsed.hostname.strip().lower()
    if host in ('localhost', 'localhost.localdomain') or host.endswith('.local'):
        raise HTTPException(422, 'Không cho phép tải ảnh từ địa chỉ nội bộ')
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == 'https' else 80))
    except socket.gaierror as exc:
        raise HTTPException(502, f'Không phân giải được tên miền ảnh: {exc}') from None
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise HTTPException(422, 'Không cho phép tải ảnh từ địa chỉ nội bộ')
    return url


def _detect_image_mime(data: bytes) -> str | None:
    if len(data) < 12:
        return None
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    return None


def fetch_safe_product_image(raw_url: str, max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
    import requests

    candidates = [raw_url]
    if '://cf.shopee.vn/file/' in raw_url:
        candidates.append(raw_url.replace('://cf.shopee.vn/file/', '://down-vn.img.susercontent.com/file/', 1))
    elif '://down-vn.img.susercontent.com/file/' in raw_url:
        candidates.append(raw_url.replace('://down-vn.img.susercontent.com/file/', '://cf.shopee.vn/file/', 1))

    headers = {
        'User-Agent': (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
            '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
        ),
        'Accept': 'image/jpeg,image/png,image/webp,*/*;q=0.8',
    }
    last_err = 'Không tải được ảnh sản phẩm'
    for candidate in candidates:
        _assert_public_http_url(candidate)
        try:
            with requests.get(
                candidate,
                headers=headers,
                timeout=15,
                stream=True,
                allow_redirects=True,
            ) as resp:
                if resp.url and resp.url != candidate:
                    _assert_public_http_url(resp.url)
                if resp.status_code != 200:
                    last_err = f'CDN trả về HTTP {resp.status_code}'
                    continue
                chunks = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise HTTPException(413, 'Ảnh sản phẩm quá lớn (>8MB)')
                    chunks.append(chunk)
                data = b''.join(chunks)
                mime = _detect_image_mime(data)
                if not mime:
                    last_err = 'Dữ liệu tải về không phải định dạng ảnh hợp lệ'
                    continue
                if mime not in ('image/jpeg', 'image/png'):
                    try:
                        import io
                        from PIL import Image
                        with Image.open(io.BytesIO(data)) as im:
                            out = io.BytesIO()
                            im.convert('RGB').save(out, format='JPEG', quality=92)
                            data = out.getvalue()
                            mime = 'image/jpeg'
                    except Exception:
                        pass
                return data, mime
        except HTTPException:
            raise
        except Exception as exc:
            last_err = str(exc)
    raise HTTPException(502, f'Không tải được ảnh sản phẩm: {last_err}')


def build_shopee_extension_zip(base_dir: str) -> bytes:
    import io
    import zipfile

    ext_dir = Path(base_dir) / 'shopee_extension'
    if not ext_dir.is_dir():
        raise HTTPException(404, 'Gói extension Shopee chưa được đóng gói trên server')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(ext_dir.rglob('*')):
            if not path.is_file():
                continue
            rel = path.relative_to(ext_dir).as_posix()
            if '__pycache__' in rel or rel.startswith('.'):
                continue
            zf.write(path, f'muse-shopee-extension/{rel}')
    return buf.getvalue()
