import os
import logging
from pydantic import BaseModel, Field, EmailStr, PrivateAttr, validator, root_validator, computed_field, model_validator, field_validator
from typing import Optional, List, Dict, Any, ForwardRef, Literal
from datetime import datetime, date, timezone
from . import models # models をインポート

logger = logging.getLogger(__name__)

VALID_TASK_TYPES = {
    "animation", "layout", "comp", "fx", "lighting", "asset",
    "programming", "design", "testing", "documentation",
    "shoot", "gs", "report", "other", "unclassified"
}

def normalize_task_type(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return "other"
    lower_s = s.lower()

    if lower_s == "aseet":
        return "asset"
    elif lower_s in ("anim", "animation"):
        return "animation"
    elif lower_s in ("comp", "compositing"):
        return "comp"
    elif lower_s in ("l//c", "task") or lower_s in ("other", "unclassified"):
        if lower_s == "other":
            return "other"
        return "unclassified"

    if lower_s in VALID_TASK_TYPES:
        return lower_s

    return "unclassified"


# --- タスクステータス正規化 (task_status_redesign_plan.md §4.2 / §5.2 準拠) ---
# 旧 API ステータス → 新体系。表記揺れの吸収も兼ねる。
API_STATUS_DEPRECATION_MAP = {
    'todo': 'mk',
    'in-progress': 'wip',
    'in_progress': 'wip',
    'review': 'qc',
    'approved': 'ap',
    'delayed': 'wip',      # 遅延はステータスから廃止、UI 派生フラグへ移行
    'retake': 'qc_fb',
    'cashing': 'caching',  # スペル修正
}

# 新ステータスのハイフン⇄アンダースコア表記揺れ救済
NEW_STATUS_ALIAS_MAP = {
    'qc-fb': 'qc_fb',
    'ap-fb': 'ap_fb',
    'dir-wt': 'dir_wt',
    'dir-ap': 'dir_ap',
    'dir-fb': 'dir_fb',
    'client-ap': 'client_ap',
}

# task_status_redesign_v2: 旧19体系 → 新10体系(wt/mk/wip/qc/qc_fb/ap/client_ap/deliver/omit/completed)への畳み込み。
# 移行マイグレーション後は不要だが、未移行の入力/レガシー値を実行時にも正規化する
# （防御的措置）。有効10値: wt/mk/wip/qc/qc_fb/ap/client_ap/deliver/omit/completed。
LEGACY_PIPELINE_COLLAPSE_MAP = {
    'modeling': 'wip',
    'lookdev': 'wip',
    'caching': 'wip',
    'rig': 'wip',
    'facial': 'wip',
    'v1qc': 'qc',
    'dir_wt': 'qc',
    'ap_fb': 'qc_fb',
    'dir_fb': 'qc_fb',
    'fix': 'client_ap',
    'dir_ap': 'ap',
}

# CSV インポート等の日本語ラベル救済
CSV_STATUS_LABEL_MAP = {
    '未着手': 'mk',
    '進行中': 'wip',
    '確認中': 'qc',
    '承認済み': 'ap',
    '完了': 'completed',
    '完了済み': 'completed',
    '遅延': 'wip',
    'リテイク': 'qc_fb',
    '対象外': 'omit',
}


def canonicalize_task_status_traced(value: Optional[str], is_csv: bool = False):
    """canonicalize_task_status と同一の変換を行い、(結果, 通った畳み込み地図名のリスト) を返す。
    地図名は監査記録用: csv_label / api_deprecation / new_status_alias / legacy_pipeline_collapse。
    地図を一つも通らなければ空リスト。変換規則の正本はこの関数(canonicalize_task_status は薄い包み)。
    """
    if value is None:
        return None, []
    # Enum 値が来た場合は文字列化
    s = str(value.value if hasattr(value, 'value') else value)
    s = s.strip().replace('　', '').replace(' ', '').lower()
    if not s:
        return None, []
    if is_csv and s in CSV_STATUS_LABEL_MAP:
        return CSV_STATUS_LABEL_MAP[s], ['csv_label']
    if s in API_STATUS_DEPRECATION_MAP:
        return API_STATUS_DEPRECATION_MAP[s], ['api_deprecation']
    maps = []
    # ハイフン表記揺れを解消してから旧19→新9へ畳み込む
    if s in NEW_STATUS_ALIAS_MAP:
        s = NEW_STATUS_ALIAS_MAP[s]
        maps.append('new_status_alias')
    if s in LEGACY_PIPELINE_COLLAPSE_MAP:
        s = LEGACY_PIPELINE_COLLAPSE_MAP[s]
        maps.append('legacy_pipeline_collapse')
    return s, maps


def canonicalize_task_status(value: Optional[str], is_csv: bool = False) -> Optional[str]:
    """タスクステータス文字列を新体系(小文字, アンダースコア形式)に正規化する。
    is_csv=True の場合は日本語ラベルも救済対象に含める。
    未知の値は素通しし、Enum 変換で最終的に弾かれる想定。
    """
    return canonicalize_task_status_traced(value, is_csv=is_csv)[0]


def _sent_status_of(data: Dict[str, Any]) -> Optional[str]:
    """モデル生成引数から送られた status の生値を文字列で取り出す(無ければ None)。
    validator が畳み込む前の値を監査記録(呼び出し側 crud)へ渡す為に使う。"""
    raw = data.get('status')
    if raw is None:
        return None
    return str(raw.value if hasattr(raw, 'value') else raw)


def _validate_status_value(raw: Any, is_csv: bool = False) -> Optional[str]:
    """schemas 内 validator 共通実装。旧→新変換と警告ログ。"""
    if raw is None:
        return None
    s = str(raw.value if hasattr(raw, 'value') else raw)
    canonical = canonicalize_task_status(s, is_csv=is_csv)
    if canonical is not None and canonical != s.strip().lower():
        logger.warning(
            "Deprecated or alias task status received: '%s' -> automatically mapped to '%s'.",
            s, canonical,
        )
    return canonical

# --- User Schemas ---

class UserBase(BaseModel):
    email: Optional[EmailStr] = None
    username: Optional[str] = None  # ユーザーID
    full_name: Optional[str] = None # 氏名
    furigana: Optional[str] = None # フリガナ
    name: Optional[str] = None # 旧フィールド（後方互換用）
    language: Optional[str] = None # 使用言語
    role: Optional[str] = 'user'
    iconUrl: Optional[str] = None
    avatar_url: Optional[str] = None
    is_active: Optional[bool] = True
    base_load_hours_per_week: Optional[float] = Field(default=0.0, ge=0.0, le=40.0, description="週あたりの定常業務時間（ベースロード）")




class UserCreate(UserBase):
    email: EmailStr
    password: str
    can_register_client_fb: Optional[bool] = False  # cmd_815 R13(作成口は admin のみ)

class UserUpdate(UserBase):
    email: Optional[EmailStr] = None
    password: Optional[str] = None
    # cmd_815 R13: 先方FB登録役の権。変更できるのは admin のみ(routers/users.py の PUT が検査)
    can_register_client_fb: Optional[bool] = None

class UserPasswordChange(BaseModel):
    current_password: str = Field(..., description="現在のパスワード")
    new_password: str = Field(..., min_length=4, description="新しいパスワード")

class AvatarUpdate(BaseModel):
    avatar_url: str

class UserResponse(UserBase):
    id: int
    email: EmailStr
    can_register_client_fb: Optional[bool] = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True

# --- Event Schemas ---

class EventBase(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    type: Optional[str] = None
    location: Optional[str] = None
    allDay: Optional[bool] = Field(default=False, alias='allDay')
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    status: Optional[str] = Field(default='offline')
    project_id: Optional[int] = None
    participants: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    user_ids: Optional[List[int]] = Field(default_factory=list)
    meeting_url: Optional[str] = None
    minutes_id: Optional[int] = None
    date: Optional[str] = None
    time: Optional[str] = None
    duration_minutes: Optional[int] = None
    # 定例の規則(受け付ける部分集合は docs/event_recurrence_2026-10-08.md)。文法外は422で断る
    recurrence_rule: Optional[str] = None

    @validator('recurrence_rule')
    def _validate_recurrence_rule(cls, v):
        from .recurrence import normalize_rule, RecurrenceError
        try:
            return normalize_rule(v)
        except RecurrenceError as e:
            raise ValueError(str(e))

    class Config:
        from_attributes = True
        validate_assignment = True

class EventCreate(EventBase):
    title: str
    type: str

class EventUpdate(EventBase):
    description: Optional[str] = None
    type: Optional[str] = None
    location: Optional[str] = None
    allDay: Optional[bool] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    status: Optional[str] = None
    project_id: Optional[int] = None
    participants: Optional[List[Dict[str, Any]]] = None
    user_ids: Optional[List[int]] = None
    date: Optional[str] = None
    time: Optional[str] = None
    duration_minutes: Optional[int] = None

class EventResponse(EventBase):
    id: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    created_by: Optional[int] = None
    updated_by: Optional[int] = None
    # 展開した回の番号(元の1件=0)。展開されていない行は None。id は元の予定のまま(書き込みも元の1件に向く)
    occurrence_index: Optional[int] = None

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }

# --- Group Schemas ---

class GroupBase(BaseModel):
    name: str
    description: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    # Add other fields like type if needed

class GroupCreate(GroupBase):
    pass


class GroupUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None


class GroupResponse(GroupBase):
    id: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    
    class Config:
        from_attributes = True # orm_mode から変更

# --- UserGroup Schemas ---

class UserGroupBase(BaseModel):
    user_id: int
    group_id: int
    role: Optional[str] = 'member' 

class UserGroupCreate(UserGroupBase):
    pass

# Define UserGroupUpdate if role update is needed
# class UserGroupUpdate(BaseModel):
#     role: Optional[str] = None

class UserGroupResponse(UserGroupBase):
    # Assuming user_id/group_id map directly
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    
    class Config:
        from_attributes = True # orm_mode から変更

# --- Project Schemas ---

class ProjectBase(BaseModel):
    name: str
    description: Optional[str] = None
    status: Optional[models.ProjectStatus] = models.ProjectStatus.PLANNING # Enum を使用し、デフォルト値を設定
    display_status: Optional[str] = 'online' # 追加
    start_date: Optional[datetime] = None # startDate -> start_date
    end_date: Optional[datetime] = None   # endDate -> end_date
    color: Optional[str] = None
    client_ref: Optional[str] = None
    phase: Optional[str] = None  # cmd_817 R50: フェーズの印(自由記述の短い語・50字まで・空は未設定)

    @validator('phase')
    def _normalize_phase(cls, v):
        if v is None:
            return None
        v = v.strip()
        if len(v) > 50:
            raise ValueError('phase は50字以内')
        return v or None

class ProjectCreate(ProjectBase):
    pass

class ProjectUpdate(ProjectBase):
    # Make fields optional for partial update
    name: Optional[str] = None
    status: Optional[models.ProjectStatus] = None # 更新時も Enum を使用
    display_status: Optional[str] = None # 更新時も追加

class ProjectResponse(ProjectBase):
    id: int # Changed to int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True # orm_mode から変更

# --- Status History Schemas ---
class StatusHistoryBase(BaseModel):
    status: models.TaskStatus
    changed_at: datetime
    changed_by: Optional[int]

    @validator('status', pre=True)
    def validate_status(cls, v):
        return _validate_status_value(v)

class StatusHistoryCreate(BaseModel):
    status: str
    changed_by: Optional[int]
    changed_at: Optional[datetime] = None

class StatusHistoryEntry(BaseModel):
    id: int
    task_id: int
    status: str
    changed_at: datetime
    changed_by: Optional[int]

    class Config:
        from_attributes = True

class StatusChangeMetric(BaseModel):
    date: datetime
    status: str
    count: int
    project_id: Optional[int]
    project_name: Optional[str]

    class Config:
        from_attributes = True

class StatusHistoryResponse(StatusHistoryBase):
    id: int
    task_id: int
    changed_at: datetime
    changed_by: Optional[int]

    # Pydantic V1 の場合
    class Config:
        # Pydantic V2 の場合: model_config = ConfigDict(from_attributes=True) 
        from_attributes = True # orm_mode から変更 

class TaskDueDateHistoryResponse(BaseModel):
    id: int
    task_id: int
    old_due_date: Optional[datetime] = None
    new_due_date: Optional[datetime] = None
    changed_at: datetime
    changed_by: Optional[int] = None
    change_source: str

    class Config:
        from_attributes = True

# --- Task Schemas ---

class TaskBase(BaseModel):
    name: str
    description: Optional[str] = None
    assigned_to: Optional[int] = None
    due_date: Optional[datetime] = None
    status: Optional[models.TaskStatus] = None
    display_status: Optional[str] = 'online' # 追加
    priority: Optional[models.TaskPriority] = None # TaskPriority列挙型を使用
    type: Optional[str] = None     # 必要であれば Enum を使用
    start_date: Optional[datetime] = None
    progress: Optional[int] = None
    cost: Optional[float] = None
    dependsOn: Optional[List[str]] = Field(default_factory=list)
    shotID: Optional[str] = None
    seqID: Optional[str] = None
    seq_id: Optional[str] = None
    shot_id: Optional[int] = None
    thread_id: Optional[int] = None
    phases: Optional[List[Dict[str, Any]]] = None
    deliverables: Optional[str] = None
    check_items: Optional[List[Dict[str, Any]]] = None
    completed_at: Optional[datetime] = None

    # 監査用: 検証(畳み込み)前に送られてきた status 生値。記録は呼び出し側(crud)が行う。
    _sent_status: Optional[str] = PrivateAttr(default=None)

    def __init__(self, **data):
        super().__init__(**data)
        self._sent_status = _sent_status_of(data)

    @validator('status', pre=True)
    def validate_status(cls, v):
        return _validate_status_value(v)

    @validator('progress', pre=True)
    def validate_progress_range(cls, v):
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f < 0:
            return 0
        if f > 100:
            return 100
        return f if isinstance(v, float) else int(round(f))

    @validator('type', pre=True)
    def validate_task_type(cls, v):
        return normalize_task_type(v)

class TaskCreate(TaskBase):
    project_id: Optional[int] = None

class TaskUpdate(BaseModel): # 更新用は Optional にすることが多い
    name: Optional[str] = None
    project_id: Optional[int] = None
    description: Optional[str] = None
    assigned_to: Optional[int] = None
    due_date: Optional[datetime] = None
    status: Optional[models.TaskStatus] = None
    display_status: Optional[str] = None # 追加
    priority: Optional[models.TaskPriority] = None # TaskPriority列挙型を使用
    type: Optional[str] = None
    start_date: Optional[datetime] = None
    progress: Optional[int] = None
    cost: Optional[float] = None
    dependsOn: Optional[List[str]] = None
    shotID: Optional[str] = None
    seqID: Optional[str] = None
    seq_id: Optional[str] = None
    shot_id: Optional[int] = None
    thread_id: Optional[int] = None
    phases: Optional[List[Dict[str, Any]]] = None
    deliverables: Optional[str] = None
    check_items: Optional[List[Dict[str, Any]]] = None

    # 監査用: 検証(畳み込み)前に送られてきた status 生値。記録は呼び出し側(crud)が行う。
    _sent_status: Optional[str] = PrivateAttr(default=None)

    def __init__(self, **data):
        super().__init__(**data)
        self._sent_status = _sent_status_of(data)

    @validator('status', pre=True)
    def validate_status_update(cls, v):
        return _validate_status_value(v)

    @validator('progress', pre=True)
    def validate_progress_range_update(cls, v):
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f < 0:
            return 0
        if f > 100:
            return 100
        return f if isinstance(v, float) else int(round(f))

    @validator('type', pre=True)
    def validate_task_type_update(cls, v):
        return normalize_task_type(v)

class TaskBulkUpdateRequest(BaseModel):
    """一括更新: 指定したタスクに同じ項目を適用"""
    task_ids: List[int]
    status: Optional[str] = None
    assigned_to: Optional[int] = None
    due_date: Optional[datetime] = None
    priority: Optional[str] = None
    description: Optional[str] = None
    start_date: Optional[datetime] = None
    cost: Optional[float] = None
    type: Optional[str] = None
    deliverables: Optional[str] = None
    check_items: Optional[List[Dict[str, Any]]] = None
    seqID: Optional[str] = None
    seq_id: Optional[str] = None

    @validator('type', pre=True)
    def validate_task_type_bulk(cls, v):
        return normalize_task_type(v)


class TaskResponse(TaskBase):
    id: int
    project_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    status_history: List[StatusHistoryResponse] = [] # status_history フィールドを追加
    status_color: Optional[str] = None
    status_label: Optional[str] = None
    status_category: Optional[str] = None
    warnings: Optional[List[Dict[str, Any]]] = None  # TASK_TRANSITION_ENFORCE=warn時の遷移警告(あれば)

    @root_validator(pre=False, skip_on_failure=True)
    def fill_task_response_status_meta(cls, values):
        from app.status_meta import get_status_color, get_status_label, get_status_category
        s = values.get('status')
        if s is not None and hasattr(s, 'value'):
            s = s.value
        values['status_color'] = get_status_color(s)
        values['status_label'] = get_status_label(s)
        values['status_category'] = get_status_category(s)
        values['seq_id'] = values.get('seqID')
        return values

    # Pydantic V1 の場合
    class Config:
        from_attributes = True # orm_mode から変更

# --- Shot Schemas ---

class ShotBase(BaseModel):
    project_id: int
    seq_code: str
    shot_code: str
    display_order: Optional[int] = 0
    status: Optional[str] = "planning"
    thumbnail_url: Optional[str] = None
    description: Optional[str] = None
    cut: Optional[str] = None
    sl_no: Optional[int] = None
    frame_in: Optional[int] = None
    frame_out: Optional[int] = None
    duration: Optional[int] = None
    second: Optional[int] = None
    frame_rem: Optional[int] = None
    action: Optional[str] = None
    dialogue: Optional[str] = None
    bg: Optional[str] = None
    ch: Optional[str] = None
    prop: Optional[str] = None
    task_lay: Optional[str] = None
    task_anim: Optional[str] = None
    task_fx: Optional[str] = None
    task_lighting: Optional[str] = None
    task_comp: Optional[str] = None
    note: Optional[str] = None
    is_deleted: bool = False
    deleted_at: Optional[datetime] = None

class ShotCreate(ShotBase):
    pass

class ShotUpdate(BaseModel):
    seq_code: Optional[str] = None
    shot_code: Optional[str] = None
    display_order: Optional[int] = None
    status: Optional[str] = None
    thumbnail_url: Optional[str] = None
    description: Optional[str] = None
    cut: Optional[str] = None
    sl_no: Optional[int] = None
    frame_in: Optional[int] = None
    frame_out: Optional[int] = None
    duration: Optional[int] = None
    second: Optional[int] = None
    frame_rem: Optional[int] = None
    action: Optional[str] = None
    dialogue: Optional[str] = None
    bg: Optional[str] = None
    ch: Optional[str] = None
    prop: Optional[str] = None
    task_lay: Optional[str] = None
    task_anim: Optional[str] = None
    task_fx: Optional[str] = None
    task_lighting: Optional[str] = None
    task_comp: Optional[str] = None
    note: Optional[str] = None

class ShotResponse(ShotBase):
    id: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True

class ShotProgressResponse(BaseModel):
    shot_id: int
    total_tasks: int
    completed_tasks: int
    average_progress: float

# --- ProjectColumnSetting Schemas ---

class ProjectColumnSettingBase(BaseModel):
    field_key: str
    is_enabled: bool = True
    display_order: Optional[int] = None
    display_label: Optional[str] = None

class ProjectColumnSettingCreate(ProjectColumnSettingBase):
    project_id: int

class ProjectColumnSettingResponse(ProjectColumnSettingBase):
    id: int
    project_id: int
    class Config:
        from_attributes = True

# --- Note Schemas ---

class NoteBase(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None  # 後方互換性のため残す
    image_urls: Optional[List[str]] = Field(default_factory=list)
    image_positions: Optional[Dict[str, Dict[str, float]]] = Field(default_factory=dict)  # {url: {x, y, width, height}}
    pdf_urls: Optional[List[str]] = Field(default_factory=list)
    pdf_positions: Optional[Dict[str, Dict[str, float]]] = Field(default_factory=dict)  # {url: {x, y, width, height}}
    audio_urls: Optional[List[str]] = Field(default_factory=list)
    audio_positions: Optional[Dict[str, Dict[str, float]]] = Field(default_factory=dict)  # {url: {x, y, width, height}}
    content_position: Optional[Dict[str, float]] = None  # {x, y, width, height}（後方互換性のため残す）
    text_boxes: Optional[List[Dict[str, Any]]] = None  # テキストボックス配列 [{id, content, x, y, width, height}]
    project_id: Optional[int] = None

class NoteCreate(NoteBase):
    pass

class NoteUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None  # 後方互換性のため残す
    image_urls: Optional[List[str]] = None
    image_positions: Optional[Dict[str, Dict[str, float]]] = None  # {url: {x, y, width, height}}
    pdf_urls: Optional[List[str]] = None
    pdf_positions: Optional[Dict[str, Dict[str, float]]] = None  # {url: {x, y, width, height}}
    audio_urls: Optional[List[str]] = None
    audio_positions: Optional[Dict[str, Dict[str, float]]] = None  # {url: {x, y, width, height}}
    content_position: Optional[Dict[str, float]] = None  # {x, y, width, height}（後方互換性のため残す）
    text_boxes: Optional[List[Dict[str, Any]]] = None  # テキストボックス配列 [{id, content, x, y, width, height}]
    project_id: Optional[int] = None

class NoteResponse(NoteBase):
    id: int
    created_by: int
    project_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }

# --- UserActivity Schemas ---

class UserActivityBase(BaseModel):
    user_id: int
    active_at: datetime
    cycle_date: datetime

class UserActivityCreate(BaseModel):
    user_id: Optional[int] = None  # 現在のユーザーから取得する場合はNone

class UserActivityResponse(UserActivityBase):
    id: int
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }


# --- Meeting Schemas ---

class MeetingBase(BaseModel):
    title: str
    project_id: int
    date: Optional[datetime] = None
    event_id: Optional[int] = None
    attendees: Optional[List[Dict[str, Any]]] = None
    version_group: Optional[str] = None

class MeetingCreate(MeetingBase):
    pass

class MeetingCreateManual(BaseModel):
    title: str
    project_id: int
    date: Optional[datetime] = None
    event_id: Optional[int] = None
    transcript: Optional[str] = None
    decisions: Optional[List[str]] = Field(default_factory=list)
    tasks: Optional[List[str]] = Field(default_factory=list)
    discussion_points: Optional[List[str]] = Field(default_factory=list)
    deadlines: Optional[List[str]] = Field(default_factory=list)
    attendees: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    version_group: Optional[str] = None

class MeetingUpdate(BaseModel):
    title: Optional[str] = None
    date: Optional[datetime] = None
    event_id: Optional[int] = None
    attendees: Optional[List[Dict[str, Any]]] = None
    status: Optional[str] = None
    audio_url: Optional[str] = None
    transcript: Optional[str] = None
    decisions: Optional[List[str]] = None
    tasks: Optional[List[str]] = None
    discussion_points: Optional[List[str]] = None
    deadlines: Optional[List[str]] = None
    version_group: Optional[str] = None

class MeetingUpdateManual(BaseModel):
    title: Optional[str] = None
    date: Optional[datetime] = None
    event_id: Optional[int] = None
    transcript: Optional[str] = None
    decisions: Optional[List[str]] = None
    tasks: Optional[List[str]] = None
    discussion_points: Optional[List[str]] = None
    deadlines: Optional[List[str]] = None
    attendees: Optional[List[Dict[str, Any]]] = None
    version_group: Optional[str] = None


class MeetingAgentResult(BaseModel):
    """議事録生成AIエージェント(別PC)からのコールバック本文。

    docs/calendar_integration_spec.md §3【ステップ3】および
    docs/minutes_agent_response_to_calendar_2026-09-24.md の回答に対応する。

    status は "completed" | "failed" | "processing"(進捗通知)。
    - analysis_seconds は小数（秒・小数第2位）で送られてくるため float で受ける。
      int で受けると小数付きの値が 422 で弾かれ、解析結果がまるごと失われる。
    - 失敗理由はエージェント側の実装では `error_message`。`error` も後方互換で受ける。
    """
    status: str
    transcript: Optional[str] = None
    decisions: Optional[List[Any]] = None
    tasks: Optional[List[Any]] = None
    discussion_points: Optional[List[Any]] = None
    deadlines: Optional[List[Any]] = None
    analysis_seconds: Optional[float] = None
    progress: Optional[int] = None
    error: Optional[str] = None
    error_message: Optional[str] = None

    @property
    def failure_reason(self) -> Optional[str]:
        return self.error_message or self.error


class MeetingPatchBody(MeetingUpdateManual):
    """PATCH /api/meetings/{id} の共用ボディ（人間の手動編集 / エージェントのコールバック）。

    status・analysis_seconds・progress はエージェント経由のときだけ反映される。
    手動編集では無視されるため、UI の挙動は従来どおり変わらない。
    """
    status: Optional[str] = None
    analysis_seconds: Optional[float] = None
    progress: Optional[int] = None
    error: Optional[str] = None
    error_message: Optional[str] = None

    @property
    def failure_reason(self) -> Optional[str]:
        return self.error_message or self.error


class MeetingTaskBase(BaseModel):
    content: str
    type: Optional[str] = None
    assignee_suggestion: Optional[str] = None
    due_date_suggestion: Optional[datetime] = None
    status: Optional[str] = "detected"
    meeting_id: int
    task_id: Optional[int] = None

class MeetingTaskCreate(MeetingTaskBase):
    pass

class MeetingTaskUpdate(BaseModel):
    content: Optional[str] = None
    type: Optional[str] = None
    assignee_suggestion: Optional[str] = None
    due_date_suggestion: Optional[datetime] = None
    status: Optional[str] = None
    task_id: Optional[int] = None

class MeetingTaskResponse(MeetingTaskBase):
    id: int
    created_at: Optional[datetime] = None
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    meeting_date: Optional[datetime] = None

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }

class MeetingResponse(MeetingBase):
    id: int
    status: str
    audio_url: Optional[str] = None
    transcript: Optional[str] = None
    decisions: Optional[List[str]] = None
    tasks: Optional[List[str]] = None
    discussion_points: Optional[List[str]] = None
    deadlines: Optional[List[str]] = None
    version_group: Optional[str] = None
    uuid: Optional[str] = None
    detected_tasks: List[MeetingTaskResponse] = []
    analysis_seconds: Optional[int] = None
    analysis_backend: Optional[str] = None  # 'local' | 'agent'（デバッグ・運用確認用）
    analysis_progress: Optional[int] = None  # エージェントから届く進捗率 0-100
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }

class OpenExplorerRequest(BaseModel):
    path: str

# --- Decision Schemas ---

class DecisionBase(BaseModel):
    content: str
    date: Optional[datetime] = None
    superseded: bool = False
    project_id: Optional[int] = None
    meeting_id: Optional[int] = None
    shot_id: Optional[int] = None
    task_id: Optional[int] = None

class DecisionCreate(DecisionBase):
    pass

class DecisionUpdate(BaseModel):
    content: Optional[str] = None
    date: Optional[datetime] = None
    superseded: Optional[bool] = None
    project_id: Optional[int] = None
    meeting_id: Optional[int] = None
    shot_id: Optional[int] = None
    task_id: Optional[int] = None

class DecisionResponse(DecisionBase):
    id: int

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }


# --- Knowledge Base Schemas ---

class KnowledgeTagBase(BaseModel):
    name: str

class KnowledgeTagCreate(KnowledgeTagBase):
    pass

class KnowledgeTagResponse(KnowledgeTagBase):
    id: int
    knowledge_item_id: int

    class Config:
        from_attributes = True

class KnowledgeItemBase(BaseModel):
    title: str
    project_id: Optional[int] = None
    file_type: str

class KnowledgeItemCreate(KnowledgeItemBase):
    file_name: str
    file_path: str
    created_by: int

class KnowledgeItemResponse(KnowledgeItemBase):
    id: int
    file_name: str
    file_path: str
    status: str
    summary: Optional[str] = None
    content_text: Optional[str] = None
    metadata_json: Optional[Dict[str, Any]] = None
    created_by: int
    created_at: datetime
    updated_at: datetime
    tags: List[KnowledgeTagResponse] = []

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }

# --- Ask API Schemas ---

class AskRequest(BaseModel):
    question: str = Field(..., description="自然言語の質問")
    project_id: Optional[int] = Field(default=None, description="経緯検索: プロジェクト絞り込み(任意・cmd_540)")
    mode: Optional[str] = Field(default="general", description="general | history(経緯検索: 決定事項の時系列を注入・cmd_540)")

class AskResponse(BaseModel):
    answer: str = Field(..., description="AIによる回答")
    sources: List[str] = Field(default_factory=list, description="根拠となった情報源（会議名など）")

# --- Score Related Schemas ---

class ScoreUserRoleBase(BaseModel):
    user_id: int
    project_id: int
    role: str

class ScoreUserRoleCreate(ScoreUserRoleBase):
    pass

class ScoreUserRoleUpdate(BaseModel):
    role: str

class ScoreUserRole(ScoreUserRoleBase):
    id: int
    class Config:
        from_attributes = True

class ProjectRolesResponse(BaseModel):
    project_id: int
    roles: Dict[str, int]

class RetakeTimecodeBase(BaseModel):
    timecode: str
    comment: Optional[str] = None
    paint_image: Optional[str] = None
    paint_mime: Optional[str] = "image/png"

class RetakeTimecodeCreate(RetakeTimecodeBase):
    pass

class RetakeTimecode(RetakeTimecodeBase):
    id: int
    retake_id: int
    has_paint: bool = False  # cmd_809 R05
    resolution_status: Optional[str] = None  # cmd_809 R06
    resolution_reason: Optional[str] = None
    resolved_at: Optional[datetime] = None
    resolved_by: Optional[int] = None
    class Config:
        from_attributes = True

def _shot_from_task_enabled() -> bool:
    """cmd_815 R22/R35: shot が無い/0 の発令を task の shot から補う。既定 on(家老裁定 12/18)。止めたい時だけ環境変数 RETAKE_SHOT_FROM_TASK を 0/false/off/no にする。"""
    return os.getenv("RETAKE_SHOT_FROM_TASK", "").strip().lower() not in ("0", "false", "off", "no")


_log = logging.getLogger(__name__)


def _alias_dual_lenient() -> bool:
    """cmd_825 amendment_1: 旧名と正名の併送を許す旗。既定 off(従前どおり 422)。RETAKE_ALIAS_DUAL_LENIENT=1/true/on/yes で on。"""
    return os.getenv("RETAKE_ALIAS_DUAL_LENIENT", "").strip().lower() in ("1", "true", "on", "yes")


class RetakeBase(BaseModel):
    shot_id: int
    overall_comment: Optional[str] = None
    status: str = "open"
    priority: Optional[str] = None
    deadline: Optional[datetime] = None
    assigned_to: Optional[int] = None

# cmd_809 R01: 受け口の別名(旧名→正名)。正名は Calendar スキーマ名。
# retake_id は廃して client_request_id、ref_* は attachments(参照の配列)へ、ref_*_count は無視。
RETAKE_KEY_ALIASES = {
    "direction": "overall_comment",
    "due_date": "deadline",
    "comments": "timecodes",
    "markers": "timecodes",
    "retake_id": "client_request_id",
}
RETAKE_SOURCES = ("internal_qc", "client_fb")


def _retake_row_has_content(tc) -> bool:
    """中身のある行 = timecode・comment・paint のいずれかが有る行(R06 で timecode 空可になる前提の定義)"""
    if isinstance(tc, dict):
        tcode, cmt, paint = tc.get("timecode"), tc.get("comment"), tc.get("paint_image")
    else:
        tcode, cmt, paint = getattr(tc, "timecode", None), getattr(tc, "comment", None), getattr(tc, "paint_image", None)
    return bool((tcode or "").strip() or (cmt or "").strip() or paint)


def _check_card_url(v):
    """cmd_817 ⑦: カードの直リンク欄は http(s) のみ(javascript: 等を画面・カードへ流さぬ)・2000字まで。空は未設定。"""
    if v is None:
        return None
    v = v.strip()
    if not v:
        return None
    if len(v) > 2000:
        raise ValueError("URL は2000字までです")
    if not (v.startswith("http://") or v.startswith("https://")):
        raise ValueError("URL は http:// か https:// で始まる直リンクのみ受け付けます")
    return v


class RetakeCreate(RetakeBase):
    # cmd_815 R22/R35: shot_id は受け口で任意に受け、RETAKE_SHOT_FROM_TASK が on(既定)の時 task の shot から補う。
    # フラグを明示的に off(0/false/off/no)にした時は従前どおり shot_id 必須(欠ければ 422)。
    shot_id: Optional[int] = None
    timecodes: List[RetakeTimecodeCreate] = []
    # --- cmd_809 契約(会議室): 全て任意。鍵=client_request_id・FB ID=client_fb_ref ---
    client_request_id: Optional[str] = Field(None, max_length=255)
    source: Literal["internal_qc", "client_fb"] = "internal_qc"
    client_fb_ref: Optional[str] = Field(None, max_length=255)
    task_id: Optional[int] = None
    task_missing_reason: Optional[str] = Field(None, max_length=255)  # 仮の名(改めがあれば従う)
    asset_id: Optional[int] = None
    asset_missing_reason: Optional[str] = Field(None, max_length=255)
    reference_url: Optional[str] = None
    attachments: Optional[List[str]] = Field(None, max_length=50)  # NAS パス等の参照のみ。本体は持たぬ
    video_url: Optional[str] = None       # cmd_817 ⑦: MP4 の直リンク(QC ページの直リンクは reference_url)
    thumbnail_url: Optional[str] = None   # cmd_817 ⑦: この FB の個別サムネ
    from_label: Optional[str] = Field(None, max_length=100)  # cmd_818 ③: 名義(例 Casper)。記録者は人のまま・利用者行は作らぬ
    received_at: Optional[datetime] = None
    thread_id: Optional[str] = Field(None, max_length=64)
    message_id: Optional[str] = Field(None, max_length=64)
    introduced_by: Optional[int] = None
    # 別名で受けた名の控え(値は入れぬ)。送り手からは受け付けぬ(validator が先に捨てる)。
    alias_used: List[str] = Field(default_factory=list, exclude=True)

    @field_validator("video_url", "thumbnail_url")
    @classmethod
    def _card_urls(cls, v):
        return _check_card_url(v)

    @model_validator(mode="before")
    @classmethod
    def _absorb_aliases(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        data.pop("alias_used", None)
        used: List[str] = []
        for alias, canon in RETAKE_KEY_ALIASES.items():
            if alias not in data:
                continue
            if data.get(alias) is None:
                data.pop(alias)
                continue
            if data.get(canon) is not None:
                if _alias_dual_lenient():
                    # cmd_825 amendment_1: 旧名+正名の併送(Score 従来方式)。正名を採り旧名を捨てる。値が違えば警告を残す
                    if data.get(alias) != data.get(canon):
                        _log.warning("retake: 旧名 '%s' と正名 '%s' が違う値で併送されました。正名を採り旧名を捨てます", alias, canon)
                    data.pop(alias)
                    used.append(alias)
                    continue
                raise ValueError(f"'{alias}' と '{canon}' が同時に送られました。正名 '{canon}' のみを送ってください")
            if alias in ("comments", "markers") and "comments" in data and "markers" in data \
                    and data.get("comments") is not None and data.get("markers") is not None \
                    and not _alias_dual_lenient():
                raise ValueError("'comments' と 'markers' が同時に送られました。正名 'timecodes' のみを送ってください")
            data[canon] = data.pop(alias)
            used.append(alias)
        # cmd_825: 整数で届いた client_request_id(retake_id 別名経由を含む)は文字列へ読み替えて受ける。bool は読み替えず 422
        _crid = data.get("client_request_id")
        if isinstance(_crid, int) and not isinstance(_crid, bool):
            data["client_request_id"] = str(_crid)
        # ref_*_count は送らず無視。ref_*(count 以外)は attachments(参照の配列)へ
        ref_keys = [k for k in list(data.keys()) if isinstance(k, str) and k.startswith("ref_")]
        refs: List[str] = []
        for k in ref_keys:
            v = data.pop(k)
            if k.endswith("_count"):
                continue
            if v is None:
                continue
            if isinstance(v, str):
                refs.append(v)
            elif isinstance(v, list) and all(isinstance(x, str) for x in v):
                refs.extend(v)
            else:
                raise ValueError(f"'{k}' は参照の文字列または文字列の配列で送ってください")
            used.append("ref_*")
        if refs:
            if data.get("attachments") is not None:
                raise ValueError("'ref_*' と 'attachments' が同時に送られました。正名 'attachments' のみを送ってください")
            data["attachments"] = refs
        # 未知キー拒否(移行完了後に環境変数で有効化。既定 off = 従前どおり黙って無視)
        if os.getenv("RETAKE_STRICT_KEYS", "").strip().lower() in ("1", "true", "on", "yes"):
            known = set(cls.model_fields.keys()) - {"alias_used"}
            unknown = sorted(k for k in data.keys() if k not in known)
            if unknown:
                raise ValueError("未知のキーは受け付けません: " + ", ".join(str(k) for k in unknown))
        data["alias_used"] = sorted(set(used))
        return data

    @model_validator(mode="after")
    def _check_contract(self):
        # R22/R35: shot_id 欠落は、補う設定(RETAKE_SHOT_FROM_TASK)が on で task_id が有る時だけ許す
        if self.shot_id is None:
            if not (_shot_from_task_enabled() and self.task_id is not None):
                raise ValueError("shot_id は必須です")
        # F1(12/17 13:04 引受): 本文もタイムコード行も無い空の発令を拒む
        if not (self.overall_comment or "").strip() and not any(_retake_row_has_content(tc) for tc in self.timecodes):
            raise ValueError("本文(overall_comment)も中身のあるタイムコード行も無い空の発令は受け付けません")
        # R19: attachments は NAS パス等の「参照」のみ。長い本体(画像のバイト列等)は保存せず拒む
        if self.attachments and any(len(a) > 1024 for a in self.attachments):
            raise ValueError("attachments は参照(パス)のみ受け付けます。本体は送らないでください(1件1024文字まで)")
        if self.client_request_id is not None and not self.client_request_id.strip():
            raise ValueError("client_request_id が空です")
        if self.source == "client_fb":
            # 先方FBは task_id 必須(無ければ無い理由を名乗る)・asset は asset_id か理由
            if self.task_id is None and not (self.task_missing_reason or "").strip():
                raise ValueError("先方FBは task_id か task_missing_reason(無い理由)のどちらかが必要です")
            if self.asset_id is None and not (self.asset_missing_reason or "").strip():
                raise ValueError("先方FBは asset_id か asset_missing_reason(無い理由)のどちらかが必要です")
        return self

class Retake(RetakeBase):
    id: int
    created_by: int
    created_at: datetime
    updated_at: Optional[datetime] = None
    status_changed_by: Optional[int] = None
    # cmd_809 R02: 契約列(読み出し用・全て任意)
    client_request_id: Optional[str] = None
    source: Optional[str] = None
    client_fb_ref: Optional[str] = None
    task_id: Optional[int] = None
    task_missing_reason: Optional[str] = None
    asset_id: Optional[int] = None
    asset_missing_reason: Optional[str] = None
    reference_url: Optional[str] = None
    attachments: Optional[str] = None
    received_at: Optional[datetime] = None
    thread_id: Optional[str] = None
    message_id: Optional[str] = None
    closed_at: Optional[datetime] = None
    closed_by: Optional[int] = None
    closed_reason: Optional[str] = None
    introduced_by: Optional[int] = None
    acknowledged_at: Optional[datetime] = None  # cmd_815 R07
    acknowledged_by: Optional[int] = None
    video_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    from_label: Optional[str] = None  # cmd_818 ③
    timecodes: List[RetakeTimecode] = []
    stage: Optional[str] = None  # cmd_809 R11: 読む時に導出(列に持たぬ)
    unacknowledged_days: Optional[int] = None  # cmd_815 R07: 未受領の経過日数(導出。受領済み・closed は None)
    current_assignee_id: Optional[int] = None  # cmd_815 R12: 読む時に task の今の担当から導出(assigned_to は発令時の値のまま)
    unresolved_rows: Optional[int] = None  # cmd_809 R06: 未対応の行数(導出)
    shot_code: Optional[str] = None
    project_name: Optional[str] = None
    assignee_name: Optional[str] = None
    creator_name: Optional[str] = None
    class Config:
        from_attributes = True

class RetakeTimecodeResolutionUpdate(BaseModel):
    resolution_status: Literal["resolved", "unresolved"]
    resolution_reason: Optional[str] = None

class RetakeRefsUpdate(BaseModel):
    thread_id: Optional[str] = Field(None, max_length=64)
    message_id: Optional[str] = Field(None, max_length=64)
    # cmd_817 ⑦(送った物だけ直す・null で消す)
    video_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    from_label: Optional[str] = Field(None, max_length=100)  # cmd_818 ③

    @field_validator("video_url", "thumbnail_url")
    @classmethod
    def _card_urls(cls, v):
        return _check_card_url(v)

class RetakeStatusUpdate(BaseModel):
    status: Literal["open", "in_progress", "closed"]


class ChangeRequestBase(BaseModel):
    shot_id: Optional[int] = None
    task_id: Optional[int] = None
    type: str
    proposed_value: Optional[str] = None
    reason: Optional[str] = None
    status: str = "pending"

class ChangeRequestCreate(ChangeRequestBase):
    pass

class ChangeRequest(ChangeRequestBase):
    id: int
    created_by: int
    created_at: datetime
    class Config:
        from_attributes = True

class TroubleBase(BaseModel):
    shot_id: int
    category: str
    description: str
    severity: Optional[str] = None
    status: str = "open"
    assigned_to: Optional[int] = None

class TroubleCreate(TroubleBase):
    pass

class Trouble(TroubleBase):
    id: int
    created_by: int
    created_at: datetime
    shot_code: Optional[str] = None
    project_name: Optional[str] = None
    reporter_name: Optional[str] = None
    assigned_to_name: Optional[str] = None
    class Config:
        from_attributes = True

class LookDistributionBase(BaseModel):
    shot_ids: List[int]
    look_dev_id: int
    status: str = "pending"
    assigned_to: int
    estimated_hours: Optional[int] = None

class LookDistributionCreate(LookDistributionBase):
    pass

class LookDistribution(LookDistributionBase):
    id: int
    created_by: int
    created_at: datetime
    result_asset_id: Optional[int] = None
    notes: Optional[str] = None
    assignee_name: Optional[str] = None
    class Config:
        from_attributes = True

class UserMessageBase(BaseModel):
    channel_id: str
    shot_id: Optional[int] = None
    body: str
    timecode: Optional[str] = None

class UserMessageCreate(UserMessageBase):
    pass

class UserMessage(UserMessageBase):
    id: int
    author_id: int
    author_name: Optional[str] = None
    author_username: Optional[str] = None
    author_email: Optional[str] = None
    created_at: datetime
    class Config:
        from_attributes = True

class AssetBase(BaseModel):
    shot_id: Optional[int] = None
    task_id: Optional[int] = None
    version: str
    file_path: str

class AssetCreate(AssetBase):
    pass

class AssetResponse(AssetBase):
    id: int
    created_by: int
    created_at: datetime
    version_duplicate: bool = False  # cmd_809 R17: 同じ カット・タスク・版 の行が他にもある(導出)
    class Config:
        from_attributes = True

class DeliveryBase(BaseModel):
    task_id: int
    status: str = "pending"
    qc_status: Optional[str] = None
    memo: Optional[str] = None

class DeliveryCreate(DeliveryBase):
    pass

class DeliveryResponse(DeliveryBase):
    id: int
    created_by: int
    created_at: datetime
    class Config:
        from_attributes = True

class DirectMessageBase(BaseModel):
    thread_id: Optional[int] = None
    recipient_id: Optional[int] = None
    body: str
    context_json: Optional[Dict[str, Any]] = None

class DirectMessageCreate(DirectMessageBase):
    sender_id: Optional[int] = None

class DirectMessageResponse(DirectMessageBase):
    id: int
    sender_id: int
    created_at: datetime
    class Config:
        from_attributes = True

class GroupDirectMessageBase(BaseModel):
    group_id: str
    body: str

class GroupDirectMessageCreate(GroupDirectMessageBase):
    sender_id: Optional[int] = None

class GroupDirectMessageResponse(GroupDirectMessageBase):
    id: int
    sender_id: int
    created_at: datetime
    class Config:
        from_attributes = True

class NotificationBase(BaseModel):
    recipient_id: int
    type: str
    title: Optional[str] = None
    body: str
    meta: Optional[Dict[str, Any]] = None
    is_read: bool = False

class NotificationCreate(BaseModel):
    recipient_id: int
    title: str
    body: str
    type: str
    meta: Optional[Dict[str, Any]] = None
    project_id: Optional[int] = None

class Notification(NotificationBase):
    id: int
    created_at: datetime
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    class Config:
        from_attributes = True

class TimecardBase(BaseModel):
    date: datetime
    clock_out_at: Optional[datetime] = None
    worked_minutes: int = 0
    break_minutes: int = 0
    memo: Optional[str] = None
    type: Optional[str] = "clock_out"
    mode: Optional[str] = "current"
    created_at: Optional[datetime] = None
    submitted_at: Optional[datetime] = None
    for_date: Optional[str] = None
    fields: Optional[Dict[str, Any]] = None

class TimecardCreate(TimecardBase):
    user_id: Optional[int] = None

class Timecard(TimecardBase):
    id: int
    user_id: int
    class Config:
        from_attributes = True

class RoutineBase(BaseModel):
    date: datetime
    condition: Optional[str] = None
    blockers: Optional[List[str]] = None
    ai_priorities_adopted: Optional[List[int]] = None

class RoutineCreate(RoutineBase):
    user_id: Optional[int] = None

class Routine(RoutineBase):
    id: int
    user_id: int
    class Config:
        from_attributes = True

# --- User Profile Expanded Schemas (§5-bis) ---

class UserProfileResponse(BaseModel):
    id: int
    username: Optional[str] = None
    full_name: Optional[str] = None
    furigana: Optional[str] = None
    language: Optional[str] = None
    email: str
    role: Optional[str] = None
    is_active: bool
    avatar_url: Optional[str] = None
    birthday: Optional[datetime] = None
    bio: Optional[str] = None
    phone: Optional[str] = None
    line_id: Optional[str] = None
    work_start_time: Optional[str] = None
    work_end_time: Optional[str] = None
    skills: Optional[List[str]] = None
    settings_json: Optional[Dict[str, Any]] = None
    google_linked: bool = False
    google_email: Optional[str] = None

    class Config:
        from_attributes = True

class UserProfileUpdate(BaseModel):
    full_name: Optional[str] = None
    furigana: Optional[str] = None
    language: Optional[str] = None
    birthday: Optional[datetime] = None
    bio: Optional[str] = None
    phone: Optional[str] = None
    line_id: Optional[str] = None
    work_start_time: Optional[str] = None
    work_end_time: Optional[str] = None
    skills: Optional[List[str]] = None
    settings_json: Optional[Dict[str, Any]] = None


class ReferenceMaterialBase(BaseModel):
    shot_id: Optional[int] = None
    task_id: Optional[int] = None
    title: str
    media_type: str  # image / video / url / memo
    file_path: str

class ReferenceMaterialCreate(ReferenceMaterialBase):
    created_by: Optional[int] = None

class ReferenceMaterial(ReferenceMaterialBase):
    id: int
    created_by: int
    created_at: datetime

    class Config:
        from_attributes = True


class DMThreadCreate(BaseModel):
    participant_ids: List[int]
    task_id: Optional[int] = None

class DMThreadResponse(BaseModel):
    thread_id: int
    participants: List[Dict[str, Any]]

    class Config:
        from_attributes = True

class DMMessageResponse(BaseModel):
    id: int
    thread_id: int
    sender_id: int
    body: str
    created_at: datetime
    read_at: Optional[datetime] = None

    class Config:
        from_attributes = True

class DMReadResponse(BaseModel):
    thread_id: int
    read_count: int


# --- Shot Import Schemas ---

class ShotImportWarning(BaseModel):
    row: int
    field: str
    level: str = "warning"
    message: str

class ShotImportPreview(BaseModel):
    total: int
    to_insert: int
    to_update: int
    to_delete_candidates: int
    unchanged: int
    warnings: List[ShotImportWarning]
    preview_rows: List[dict]

class ShotImportResult(BaseModel):
    inserted: int
    updated: int
    deleted_candidates: int
    skipped: int
    warnings: List[ShotImportWarning]

# ---- BugReport ----
class BugReportCreate(BaseModel):
    title: str
    description: str
    severity: Literal["low", "medium", "high", "critical"] = "medium"
    page_url: Optional[str] = None
    operation_log: Optional[str] = None

class BugReportResponse(BaseModel):
    id: int
    reporter_name: str
    title: str
    description: Optional[str] = None
    severity: str
    status: str
    page_url: Optional[str] = None
    created_at: datetime
    class Config:
        from_attributes = True

class BugReportRecentItem(BaseModel):
    id: int
    reporter_name: str
    title: str
    description: Optional[str] = None
    severity: str
    status: str
    page_url: Optional[str] = None
    created_at: datetime
    class Config:
        from_attributes = True


# --- Readonly API Schemas (Score向け read-only 広域参照API) ---

class ReadonlyProject(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    color: Optional[str] = None
    display_status: Optional[str] = None
    client_ref: Optional[str] = None   # cmd_820 (d): 追加のみ(webhook の欄と揃える・差分で拾った案件を突合できるように)
    phase: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ReadonlyShot(BaseModel):
    id: int
    project_id: int
    seq_code: str
    shot_code: str
    display_order: Optional[int] = None
    status: Optional[str] = None
    thumbnail_url: Optional[str] = None
    description: Optional[str] = None
    cut: Optional[str] = None
    sl_no: Optional[int] = None
    frame_in: Optional[int] = None
    frame_out: Optional[int] = None
    duration: Optional[int] = None
    second: Optional[int] = None
    frame_rem: Optional[int] = None
    action: Optional[str] = None
    dialogue: Optional[str] = None
    bg: Optional[str] = None
    ch: Optional[str] = None
    prop: Optional[str] = None
    task_lay: Optional[str] = None
    task_anim: Optional[str] = None
    task_fx: Optional[str] = None
    task_lighting: Optional[str] = None
    task_comp: Optional[str] = None
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ReadonlyTask(BaseModel):
    id: int
    project_id: Optional[int] = None
    name: str
    description: Optional[str] = None
    assigned_to: Optional[int] = None
    due_date: Optional[datetime] = None
    start_date: Optional[datetime] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    type: Optional[str] = None
    progress: Optional[int] = None
    cost: Optional[float] = None
    dependsOn: Optional[List[Any]] = None
    shotID: Optional[str] = None
    seqID: Optional[str] = None
    seq_id: Optional[str] = None
    shot_id: Optional[int] = None
    phases: Optional[List[Any]] = None
    deliverables: Optional[str] = None
    check_items: Optional[List[Any]] = None
    display_status: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    status_color: Optional[str] = None
    status_label: Optional[str] = None
    status_category: Optional[str] = None
    thread_id: Optional[int] = None
    shot_code: Optional[str] = None

    @root_validator(pre=False, skip_on_failure=True)
    def fill_readonly_status_meta(cls, values):
        from app.status_meta import get_status_color, get_status_label, get_status_category
        s = values.get('status')
        if s is not None and hasattr(s, 'value'):
            s = s.value
        values['status_color'] = get_status_color(s)
        values['status_label'] = get_status_label(s)
        values['status_category'] = get_status_category(s)
        values['seq_id'] = values.get('seqID')
        return values

    class Config:
        from_attributes = True


class ReadonlyTaskThread(BaseModel):
    task_id: int
    thread_id: Optional[int] = None

    class Config:
        from_attributes = True


class ReadonlyUser(BaseModel):
    id: int
    name: Optional[str] = None
    full_name: Optional[str] = None
    username: Optional[str] = None
    role: Optional[str] = None
    avatar_url: Optional[str] = None
    is_active: bool
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ReadonlyEvent(BaseModel):
    id: int
    project_id: Optional[int] = None
    title: str
    description: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    location: Optional[str] = None
    meeting_url: Optional[str] = None
    type: Optional[str] = None

    allDay: Optional[bool] = None
    status: Optional[str] = None
    user_ids: Optional[List[int]] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    date: Optional[str] = None
    time: Optional[str] = None
    duration_minutes: Optional[int] = None
    recurrence_rule: Optional[str] = None
    occurrence_index: Optional[int] = None

    class Config:
        from_attributes = True


class ReadonlyScoreUserRole(BaseModel):
    id: int
    user_id: int
    project_id: int
    role: str

    class Config:
        from_attributes = True


class ReadonlyNotification(BaseModel):
    id: int
    type: str
    is_read: bool
    created_at: datetime

    class Config:
        from_attributes = True


class ReadonlyMeeting(BaseModel):
    id: int
    project_id: int
    event_id: Optional[int] = None
    title: str
    date: Optional[datetime] = None
    status: Optional[str] = None
    transcript: Optional[str] = None
    decisions: Optional[List[Any]] = None
    tasks: Optional[List[Any]] = None
    discussion_points: Optional[List[Any]] = None
    deadlines: Optional[List[Any]] = None
    version_group: Optional[str] = None
    attendees: Optional[List[Any]] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ReadonlyDecision(BaseModel):
    id: int
    meeting_id: Optional[int] = None
    project_id: Optional[int] = None
    shot_id: Optional[int] = None
    task_id: Optional[int] = None
    content: str
    date: Optional[datetime] = None
    superseded: bool
    source: Optional[str] = None            # cmd_820 (e): 追加のみ(外から受けた決定の出典。既存行は null)
    source_ref: Optional[str] = None
    recorded_by: Optional[int] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ReadonlyRetakeTimecode(BaseModel):
    id: int
    timecode: str
    comment: Optional[str] = None
    has_paint: bool = False
    resolution_status: Optional[str] = None
    resolution_reason: Optional[str] = None
    resolved_at: Optional[datetime] = None
    resolved_by: Optional[int] = None

    class Config:
        from_attributes = True


class ReadonlyRetake(BaseModel):
    id: int
    shot_id: int
    overall_comment: Optional[str] = None
    status: str
    priority: Optional[str] = None
    deadline: Optional[datetime] = None
    assigned_to: Optional[int] = None
    created_by: int
    created_at: datetime
    updated_at: Optional[datetime] = None
    status_changed_by: Optional[int] = None
    # cmd_809 R02: 契約列(読み出し用・全て任意)
    client_request_id: Optional[str] = None
    source: Optional[str] = None
    client_fb_ref: Optional[str] = None
    task_id: Optional[int] = None
    task_missing_reason: Optional[str] = None
    asset_id: Optional[int] = None
    asset_missing_reason: Optional[str] = None
    reference_url: Optional[str] = None
    attachments: Optional[str] = None
    received_at: Optional[datetime] = None
    thread_id: Optional[str] = None
    message_id: Optional[str] = None
    closed_at: Optional[datetime] = None
    closed_by: Optional[int] = None
    closed_reason: Optional[str] = None
    introduced_by: Optional[int] = None
    acknowledged_at: Optional[datetime] = None  # cmd_815 R07
    acknowledged_by: Optional[int] = None
    video_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    from_label: Optional[str] = None  # cmd_818 ③
    shot_code: Optional[str] = None   # cmd_818 ⑦: カット名(読取時に shot_id から導出・列は増やさぬ)
    timecodes: List[ReadonlyRetakeTimecode] = []
    stage: Optional[str] = None
    unacknowledged_days: Optional[int] = None  # cmd_815 R07
    current_assignee_id: Optional[int] = None  # cmd_815 R12
    unresolved_rows: Optional[int] = None

    class Config:
        from_attributes = True


class ReadonlyAsset(BaseModel):
    id: int
    shot_id: Optional[int] = None
    task_id: Optional[int] = None
    version: str
    file_path: Optional[str] = None
    filename: Optional[str] = None
    created_by: int
    created_at: datetime

    class Config:
        from_attributes = True


class ReadonlyTaskStatusHistory(BaseModel):
    id: int
    task_id: int
    status: str
    changed_at: datetime
    changed_by: Optional[int] = None
    change_source: Optional[str] = None

    class Config:
        from_attributes = True



class ReadonlyListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: List[Any]
    next_cursor: Optional[str] = None  # cursor 指定時のみ。続きが無ければ null

