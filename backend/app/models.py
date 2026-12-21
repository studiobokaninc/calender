from sqlalchemy import Boolean, Column, ForeignKey, Integer, String, DateTime, Float, Text, Enum, JSON, UniqueConstraint, Index
from sqlalchemy.orm import relationship, Mapped, mapped_column, selectinload
import enum
from typing import List, Optional, Dict, Any
from datetime import datetime
from .timezone import now_jst_naive
from .database import Base

class ProjectStatus(str, enum.Enum):
    PLANNING = "planning"
    IN_PROGRESS = "in-progress"
    COMPLETED = "completed"
    ON_HOLD = "on-hold"
    CANCELLED = "cancelled"
    DELAYED = "delayed"

class ProjectPriority(str, enum.Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

class TaskStatus(str, enum.Enum):
    # 状態カテゴリ「未着手」
    MK = "mk"
    # 状態カテゴリ「進行中」(共通 + 工程別)
    WIP = "wip"
    MODELING = "modeling"
    LOOKDEV = "lookdev"
    CACHING = "caching"
    RIG = "rig"
    FACIAL = "facial"
    # 状態カテゴリ「チェック・FB」
    V1QC = "v1qc"
    QC = "qc"
    QC_FB = "qc_fb"
    AP = "ap"
    AP_FB = "ap_fb"
    DIR_WT = "dir_wt"
    DIR_AP = "dir_ap"
    DIR_FB = "dir_fb"
    FIX = "fix"
    # 状態カテゴリ「完了」(V2: ap/client_ap/deliver を完了扱い)
    CLIENT_AP = "client_ap"  # V2 新設: クライアント承認 (完了カテゴリ)
    DELIVER = "deliver"
    COMPLETED = "completed"
    # 状態カテゴリ「対象外・待機」
    OMIT = "omit"
    WT = "wt"
    # NOTE (task_status_redesign_v2): 有効ステータスは10種
    #   wt / mk / wip / qc / qc_fb / ap / client_ap / deliver / omit / completed
    # それ以外 (modeling/lookdev/caching/rig/facial/v1qc/ap_fb/dir_wt/dir_ap/dir_fb/fix)
    # は旧19体系のレガシー値。移行マイグレーション後は新規書き込みされないが、
    # 未移行レコードの ORM 読み込み互換のため Enum メンバーとしては残置する。
    # ステータス集合の判定は status_meta.py の COMPLETED_STATUSES 等を参照すること。

class TaskPriority(str, enum.Enum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"

class TaskType(str, enum.Enum):
    DESIGN = "design"
    DOCUMENTATION = "documentation"
    TESTING = "testing"
    REVIEW = "review"
    MEETING = "meeting"
    FX = "fx"
    ASSET = "asset"
    ANIMATION = "animation"
    LIGHTING = "lighting"
    COMP = "comp"

class EventType(str, enum.Enum):
    MEETING = "Meeting"
    DEADLINE = "Deadline"
    MILESTONE = "Milestone"
    WORKSHOP = "Workshop"
    GENERIC = "Generic"
    TASK = "Task"

class GroupType(str, enum.Enum):
    DEPARTMENT = "department"
    PROJECT = "project"
    CROSS_FUNCTIONAL = "cross-functional"

class GroupRole(str, enum.Enum):
    LEADER = "leader"
    MEMBER = "member"
    OBSERVER = "observer"

class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[Optional[str]] = mapped_column(index=True)
    email: Mapped[str] = mapped_column(unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column()
    role: Mapped[Optional[str]] = mapped_column()
    created_at: Mapped[Optional[datetime]] = mapped_column()
    updated_at: Mapped[Optional[datetime]] = mapped_column()
    username: Mapped[Optional[str]] = mapped_column(unique=True, index=True)
    full_name: Mapped[Optional[str]] = mapped_column(index=True)
    furigana: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # 氏名のフリガナ
    language: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)  # 使用言語 (例: ja, en)
    base_load_hours_per_week: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=0.0)
    avatar_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # §5-bis ユーザープロフィール拡張用フィールド
    birthday: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    bio: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    line_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    work_start_time: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    work_end_time: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    skills: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    settings_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    google_linked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default="0")
    google_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # cmd_815 R13: 先方FB登録役の権(利用者単位・既定0=無し)。admin は列に関わらず登録できる
    can_register_client_fb: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True, default=False, server_default="0")




class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)
    start_date: Mapped[Optional[datetime]] = mapped_column()
    end_date: Mapped[Optional[datetime]] = mapped_column()
    budget: Mapped[Optional[float]] = mapped_column()
    status: Mapped[Optional[ProjectStatus]] = mapped_column()
    priority: Mapped[Optional[ProjectPriority]] = mapped_column()
    display_status: Mapped[str] = mapped_column(String, default='online', index=True)
    color: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)   # cmd_820 (d): 新設時に入る(既存行は NULL のまま・DDL 不変)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)   # onupdate は足さぬ(crud.update_project が自分で入れる)
    client_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, unique=True, index=True)
    phase: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)  # cmd_817 R50: フェーズの印(自由記述の短い語・語彙は固定せぬ・未設定=NULL)

class TaskChangeSource(str, enum.Enum):
    MANUAL = "manual"
    BULK_UPDATE = "bulk_update"
    MCP = "mcp"
    SYSTEM = "system"

class TaskStatusHistory(Base):
    __tablename__ = "task_status_history"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    status: Mapped[TaskStatus] = mapped_column()
    changed_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    changed_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=True)
    change_source: Mapped[Optional[str]] = mapped_column(String, nullable=True, default='manual')

    task: Mapped["Task"] = relationship(back_populates="status_history")


class TaskDueDateHistory(Base):
    __tablename__ = "task_due_date_history"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    old_due_date: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    new_due_date: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    changed_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    changed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    change_source: Mapped[TaskChangeSource] = mapped_column(String, default=TaskChangeSource.MANUAL, nullable=False)

    task: Mapped["Task"] = relationship(back_populates="due_date_history")


class Shot(Base):
    __tablename__ = "shots"
    __table_args__ = (UniqueConstraint('project_id', 'seq_code', 'shot_code', name='uix_project_seq_shot'),)

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    seq_code: Mapped[str] = mapped_column(String(50), index=True)
    shot_code: Mapped[str] = mapped_column(String(50), index=True)
    display_order: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(50), default="planning")
    thumbnail_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    # --- shotlist import columns (cmd_481) ---
    cut = Column(String(20), nullable=True, index=True)
    sl_no = Column(Integer, nullable=True)
    frame_in = Column(Integer, nullable=True)
    frame_out = Column(Integer, nullable=True)
    duration = Column(Integer, nullable=True)
    second = Column(Integer, nullable=True)
    frame_rem = Column(Integer, nullable=True)
    action = Column(Text, nullable=True)
    dialogue = Column(Text, nullable=True)
    bg = Column(Text, nullable=True)
    ch = Column(Text, nullable=True)
    prop = Column(Text, nullable=True)
    task_lay = Column(Text, nullable=True)
    task_anim = Column(Text, nullable=True)
    task_fx = Column(Text, nullable=True)
    task_lighting = Column(Text, nullable=True)
    task_comp = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
    is_deleted = Column(Boolean(create_constraint=False), nullable=False,
                        default=False, server_default='0')
    deleted_at = Column(DateTime, nullable=True)

    project: Mapped["Project"] = relationship("Project")

class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)
    assigned_to: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    due_date: Mapped[Optional[datetime]] = mapped_column()
    status: Mapped[Optional[TaskStatus]] = mapped_column(index=True)
    priority: Mapped[Optional[TaskPriority]] = mapped_column()
    type: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # Enum → String に変更（任意の値を許容）
    start_date: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    progress: Mapped[Optional[int]] = mapped_column(nullable=True)
    cost: Mapped[Optional[float]] = mapped_column(nullable=True)
    dependsOn: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    shotID: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    seqID: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    shot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("shots.id", ondelete="SET NULL"), index=True, nullable=True)
    thread_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    phases: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    deliverables: Mapped[Optional[str]] = mapped_column(Text, nullable=True) # 提出物
    check_items: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True) # 確認事項
    auto_started: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_delayed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[Optional[datetime]] = mapped_column()
    display_status: Mapped[str] = mapped_column(String, default='online', index=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column()
    completed_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

    assignee: Mapped[Optional["User"]] = relationship("User")
    project: Mapped[Optional["Project"]] = relationship("Project")
    shot: Mapped[Optional["Shot"]] = relationship("Shot")

    @property
    def shot_code(self) -> Optional[str]:
        return self.shot.shot_code if self.shot else None

    status_history: Mapped[List["TaskStatusHistory"]] = relationship(
        back_populates="task",
        order_by="TaskStatusHistory.changed_at",
        cascade="all, delete-orphan"
    )

    due_date_history: Mapped[List["TaskDueDateHistory"]] = relationship(
        back_populates="task",
        order_by="TaskDueDateHistory.changed_at.asc(), TaskDueDateHistory.id.asc()",
        cascade="all, delete-orphan"
    )

class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str] = mapped_column(index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)
    start_time: Mapped[datetime] = mapped_column()
    end_time: Mapped[datetime] = mapped_column()
    location: Mapped[Optional[str]] = mapped_column()
    type: Mapped[EventType] = mapped_column(nullable=False)
    allDay: Mapped[Optional[bool]] = mapped_column(nullable=True)
    participants: Mapped[Optional[List[dict]]] = mapped_column(JSON, nullable=True)
    user_ids: Mapped[Optional[List[int]]] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String, default='offline', index=True)
    meeting_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    minutes_id: Mapped[Optional[int]] = mapped_column(ForeignKey("meetings.id"), nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column()
    updated_at: Mapped[Optional[datetime]] = mapped_column()
    # 定例の規則(iCalendar RRULEの部分集合。app/recurrence.py)。NULL=規則なし。展開は読み出し時のみでDBは1行のまま
    recurrence_rule: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    @property
    def date(self) -> Optional[str]:
        if self.start_time:
            return self.start_time.date().isoformat()
        return None

    @property
    def time(self) -> Optional[str]:
        if self.start_time and not self.allDay:
            return self.start_time.time().strftime("%H:%M")
        return None

    @property
    def duration_minutes(self) -> Optional[int]:
        if self.start_time and self.end_time:
            delta = self.end_time - self.start_time
            return int(delta.total_seconds() / 60)
        return None

class Group(Base):
    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(index=True)
    description: Mapped[Optional[str]] = mapped_column(Text)
    type: Mapped[Optional[GroupType]] = mapped_column()
    start_date: Mapped[Optional[datetime]] = mapped_column()
    end_date: Mapped[Optional[datetime]] = mapped_column()
    created_at: Mapped[Optional[datetime]] = mapped_column()
    updated_at: Mapped[Optional[datetime]] = mapped_column()

class UserGroup(Base):
    __tablename__ = "user_groups"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id"), primary_key=True)
    role: Mapped[Optional[GroupRole]] = mapped_column()
    created_at: Mapped[Optional[datetime]] = mapped_column()
    updated_at: Mapped[Optional[datetime]] = mapped_column()

class DmThreadParticipant(Base):
    __tablename__ = "dm_thread_participants"

    thread_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    created_at: Mapped[Optional[datetime]] = mapped_column()

class TaskDmThread(Base):
    """タスク専用DMスレッドの対応表（task_id ⇄ thread_id）。FKは付けない素の整数。"""
    __tablename__ = "task_dm_threads"

    task_id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(nullable=False, unique=True)
    created_at: Mapped[Optional[datetime]] = mapped_column()

class Note(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    title: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    image_urls: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)  # 画像のパスをリストで保存
    image_positions: Mapped[Optional[Dict[str, Dict[str, float]]]] = mapped_column(JSON, nullable=True)  # 画像の位置情報 {url: {x, y, width, height}}
    pdf_urls: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)  # PDFのパスをリストで保存
    pdf_positions: Mapped[Optional[Dict[str, Dict[str, float]]]] = mapped_column(JSON, nullable=True)  # PDFの位置情報 {url: {x, y, width, height}}
    audio_urls: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)  # 音声のパスをリストで保存
    audio_positions: Mapped[Optional[Dict[str, Dict[str, float]]]] = mapped_column(JSON, nullable=True)  # 音声の位置情報 {url: {x, y, width, height}}
    content_position: Mapped[Optional[Dict[str, float]]] = mapped_column(JSON, nullable=True)  # テキストボックスの位置情報 {x, y, width, height}（後方互換性のため残す）
    text_boxes: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)  # テキストボックス配列 [{id, content, x, y, width, height}]
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    owner: Mapped["User"] = relationship("User")
    project: Mapped[Optional["Project"]] = relationship("Project")

class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    conversation_id: Mapped[str] = mapped_column(String(255), index=True)
    role: Mapped[str] = mapped_column(String(50)) # user, model, system
    content: Mapped[str] = mapped_column(Text)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

class UserActivity(Base):
    __tablename__ = "user_activities"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    active_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)  # アクティブになった日時
    cycle_date: Mapped[datetime] = mapped_column(index=True)  # 周期日（その日の5:00を基準とした日付）
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    user: Mapped["User"] = relationship("User")


class UserGoogleToken(Base):
    """DEPRECATED: ユーザー個人ごとのOAuth連携方式の名残。共有アカウント方式(GoogleSharedAccount/
    UserPersonalCalendar)に置き換え済みのため、コードからは参照されない。ロールバック用に残置。"""
    __tablename__ = "user_google_tokens"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    calendar_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)


class GoogleSharedAccount(Base):
    """Googleカレンダー連携用の共有アカウント(シングルトン、常に1行のみ)。
    管理者が1度だけOAuth連携し、このトークンで全社員の個人カレンダーを作成・共有する。"""
    __tablename__ = "google_shared_account"

    id: Mapped[int] = mapped_column(primary_key=True)  # 常に 1 を使う
    google_account_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    connected_by_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | error
    last_refresh_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_refresh_error_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)


class UserPersonalCalendar(Base):
    """共有アカウント内に作成された、社員ごとの個人専用カレンダー(本人のメールアドレスに共有済み)。"""
    __tablename__ = "user_personal_calendars"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    calendar_id: Mapped[str] = mapped_column(String(255))
    shared_email: Mapped[str] = mapped_column(String(255))
    acl_rule_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    acl_status: Mapped[str] = mapped_column(String(20), default="shared")  # shared | error
    events_sync_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)


class TaskGoogleSync(Base):
    """タスクをユーザーの Google カレンダーに表示する紐付け（ユーザー・タスクごと）"""
    __tablename__ = "task_google_sync"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    google_event_id: Mapped[str] = mapped_column(String(512), index=True)  # Google Calendar のイベント ID
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)


class ProjectGoogleSync(Base):
    """プロジェクトをユーザーの Google カレンダーに表示する紐付け"""
    __tablename__ = "project_google_sync"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    google_event_id: Mapped[str] = mapped_column(String(512), index=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)


class EventGoogleSync(Base):
    """イベントをユーザーの Google カレンダーに表示する紐付け"""
    __tablename__ = "event_google_sync"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True)
    google_event_id: Mapped[str] = mapped_column(String(512), index=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)


class Meeting(Base):
    __tablename__ = "meetings"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str] = mapped_column(index=True)
    date: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    status: Mapped[str] = mapped_column(String(50), default="pending", index=True) # pending, processing, completed, failed
    audio_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # 保存先パス
    analysis_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 議事録生成(文字起こし＋抽出)にかかった秒数
    # 解析をどこで実行したか: 'local'(自プロセス内のMeetingAnalyzer) / 'agent'(別PCの議事録AIエージェント)
    # エージェント経路のジョブは別マシンで動いているため、こちらの再起動では死なない。
    # cleanup_orphaned_meetings() がローカルの死んだタスクと区別するために使う。
    analysis_backend: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    agent_dispatched_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)  # エージェントへ委譲した時刻
    analysis_progress: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # エージェントから届く進捗率 0-100
    transcript: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decisions: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    tasks: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    discussion_points: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    deadlines: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    version_group: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    event_id: Mapped[Optional[int]] = mapped_column(ForeignKey("events.id"), nullable=True)
    attendees: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    uuid: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    project: Mapped["Project"] = relationship("Project")
    detected_tasks: Mapped[List["MeetingTask"]] = relationship("MeetingTask", back_populates="meeting", cascade="all, delete-orphan")


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (Index("uq_decisions_source_client_request", "source", "client_request_id", unique=True),)   # cmd_820 (e): NULL は衝突せぬ(既存行は NULL)

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    meeting_id: Mapped[Optional[int]] = mapped_column(ForeignKey("meetings.id"), nullable=True)
    content: Mapped[str] = mapped_column(Text)
    date: Mapped[datetime] = mapped_column(default=now_jst_naive)
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True, nullable=True)
    shot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("shots.id", ondelete="SET NULL"), nullable=True, index=True)
    task_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True)
    # cmd_820 (e)/§22: 外から受ける決定の出典・冪等・記録者(全て NULL 可・既存行は NULL=議事録の解析由来)。既存表ゆえ db_auto_migrate の ALTER が必須
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    client_request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    recorded_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)   # 素の整数(FK なし)
    created_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

    meeting: Mapped[Optional["Meeting"]] = relationship("Meeting")
    project: Mapped[Optional["Project"]] = relationship("Project")
    shot: Mapped[Optional["Shot"]] = relationship("Shot")
    task: Mapped[Optional["Task"]] = relationship("Task")


class MeetingTask(Base):
    __tablename__ = "meeting_tasks"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id"), index=True)
    content: Mapped[str] = mapped_column(Text)
    type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    assignee_suggestion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    due_date_suggestion: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="detected") # detected, adopted, dismissed
    task_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tasks.id"), nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    meeting: Mapped["Meeting"] = relationship("Meeting", back_populates="detected_tasks")
    task: Mapped[Optional["Task"]] = relationship("Task")

    @property
    def project_id(self) -> Optional[int]:
        if self.meeting:
            return self.meeting.project_id
        return None

    @property
    def project_name(self) -> str:
        if self.meeting and self.meeting.project:
            return self.meeting.project.name
        return "不明"

    @property
    def meeting_date(self) -> Optional[datetime]:
        if self.meeting:
            return self.meeting.date
        return None

class KnowledgeItem(Base):
    __tablename__ = "knowledge_items"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True, nullable=True)
    title: Mapped[str] = mapped_column(index=True)
    file_name: Mapped[str] = mapped_column(index=True)
    file_path: Mapped[str] = mapped_column(Text) # Local path or URL
    file_type: Mapped[str] = mapped_column(String(50)) # pdf, excel, ppt, image, audio, doc
    status: Mapped[str] = mapped_column(String(50), default="pending", index=True) # pending, processing, completed, failed
    
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True) # OCR results, transcriptions, or doc content
    metadata_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True) # AI extracted metadata
    
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive)

    project: Mapped[Optional["Project"]] = relationship("Project")
    creator: Mapped["User"] = relationship("User", foreign_keys=[created_by])
    tags: Mapped[List["KnowledgeTag"]] = relationship("KnowledgeTag", back_populates="knowledge_item", cascade="all, delete-orphan")

class KnowledgeTag(Base):
    __tablename__ = "knowledge_tags"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    knowledge_item_id: Mapped[int] = mapped_column(ForeignKey("knowledge_items.id"), index=True)
    name: Mapped[str] = mapped_column(index=True)

    knowledge_item: Mapped["KnowledgeItem"] = relationship("KnowledgeItem", back_populates="tags")

# --- Score Related Models ---

class ScoreUserRole(Base):
    __tablename__ = "score_user_roles"
    __table_args__ = (
        # 1 user は 1 project につき 1 role のみ
        UniqueConstraint('user_id', 'project_id', name='uix_user_project'),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(50)) # director, compositor, etc.

class Retake(Base):
    __tablename__ = "retakes"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    shot_id: Mapped[int] = mapped_column(ForeignKey("shots.id", ondelete="CASCADE"), index=True)
    overall_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="open") # open, in_progress, closed
    priority: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    deadline: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    assigned_to: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    status_changed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)

    # --- cmd_809 R02: 会議室契約の追加列(全て NULL 可。既存行は NULL/既定値のまま温存) ---
    # 実表への反映は db_auto_migrate.py (ALTER TABLE ADD COLUMN)。ALTER 側には REFERENCES を書かぬ。
    client_request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # 冪等の鍵: (source, client_request_id) で一意
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, default="internal_qc", server_default="internal_qc")  # internal_qc | client_fb。既存行は internal_qc 扱い
    client_fb_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)  # 先方FBの外部ID。一意にせぬ(索引のみ)
    task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # 素の整数(FK無し)
    task_missing_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # 仮の名(asset_missing_reason と同流儀)
    asset_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 素の整数(FK無し)
    asset_missing_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    reference_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attachments: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON文字列(NASパス参照の配列。本体は持たぬ)
    received_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)  # 社内に届いた時刻(先方FBは Discord 投稿時刻)
    thread_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    message_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    closed_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    closed_reason: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)  # ap | successor | client_ap | manual
    introduced_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 伝えた人(実在 id のみ・推して埋めぬ)
    # cmd_815 R07: 受領(作業側が明示して返した時だけ書く。GET では付けぬ)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    acknowledged_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 素の整数(FK無し)
    # cmd_817 ⑦: 1 FB=1 カードの MP4 直リンクと個別サムネ(任意・http(s) のみ・既存行は NULL)。
    # Score QC ページの直リンクは既存の reference_url を使う(足軽1号の対応表 817_card_map.md の結論・専用欄は重ねぬ)。
    video_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)      # MP4 の直リンク
    thumbnail_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # この FB の個別サムネ(shot.thumbnail_url はカット単位で別)
    # cmd_818 ③: 名義(合意記録の from_label と同じ流儀)。記録者(created_by)は実在の人のまま・名義だけ Casper 等と明記する自由記述。
    # 利用者行は作らぬ。既存行は NULL(=名義なし)。
    from_label: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    # --- cmd_822 ①: 球の所在(worker|internal_review|client・NULL=不明)。最後の変更者・時刻のみ(履歴は持たぬ)。素の整数・FKなし ---
    ball: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ball_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ball_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

    timecodes: Mapped[List["RetakeTimecode"]] = relationship("RetakeTimecode", back_populates="retake", cascade="all, delete-orphan")

class RetakeTimecode(Base):
    __tablename__ = "retake_timecodes"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    retake_id: Mapped[int] = mapped_column(ForeignKey("retakes.id", ondelete="CASCADE"), index=True)
    timecode: Mapped[str] = mapped_column(String(20))
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    paint_image: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    paint_mime: Mapped[str] = mapped_column(String(50), default="image/png", nullable=False)
    # cmd_809 R06: 行ごとの対応結果(全て NULL 可)。timecode は NOT NULL のまま「空文字を許す」(スキーマ検査のみ緩める)
    resolution_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # resolved(対応済) | unresolved(未対応) | NULL(未記入=未対応扱い)
    resolution_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    resolved_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    @property
    def has_paint(self) -> bool:
        """cmd_809 R05: 一覧は本体を載せず has_paint と取得先のみ(Step A では本体も残す)"""
        return bool(self.paint_image)

    retake: Mapped["Retake"] = relationship("Retake", back_populates="timecodes")

class ChangeRequest(Base):
    __tablename__ = "change_requests"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    shot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("shots.id"), nullable=True)
    task_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tasks.id"), nullable=True)
    type: Mapped[str] = mapped_column(String(50)) # deadline_extension, etc.
    proposed_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="pending")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)

class Trouble(Base):
    __tablename__ = "troubles"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    shot_id: Mapped[int] = mapped_column(ForeignKey("shots.id"), index=True)
    category: Mapped[str] = mapped_column(String(50))
    description: Mapped[str] = mapped_column(Text)
    severity: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="open")
    assigned_to: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)

class LookDistribution(Base):
    __tablename__ = "look_distributions"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    shot_ids: Mapped[List[int]] = mapped_column(JSON)
    look_dev_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(50), default="pending")
    assigned_to: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)
    estimated_hours: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    result_asset_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

class UserMessage(Base):
    __tablename__ = "user_messages"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    channel_id: Mapped[str] = mapped_column(String(100), index=True)
    shot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("shots.id"), nullable=True, index=True)
    body: Mapped[str] = mapped_column(Text)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)
    timecode: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    shot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("shots.id", ondelete="CASCADE"), nullable=True, index=True)
    task_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True)
    version: Mapped[str] = mapped_column(String(50))
    file_path: Mapped[str] = mapped_column(Text)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)

class Delivery(Base):
    __tablename__ = "deliveries"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(50), default="pending")
    qc_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    memo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)

    # --- cmd_822 ①: 球の所在(worker|internal_review|client・NULL=不明)。最後の変更者・時刻のみ(履歴は持たぬ)。素の整数・FKなし ---
    ball: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ball_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ball_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    # cmd_822 ③: 提出の版・対応 Asset(実在検査のみ・FKなし)・出荷した日時(人の申告)。NULL=不明。
    version: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    asset_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    shipped_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

class DirectMessage(Base):
    __tablename__ = "direct_messages"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    thread_id: Mapped[int] = mapped_column(Integer, index=True)
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    body: Mapped[str] = mapped_column(Text)
    context_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)
    read_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

class GroupDirectMessage(Base):
    __tablename__ = "group_direct_messages"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    group_id: Mapped[str] = mapped_column(String(100), index=True)
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)

class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    type: Mapped[str] = mapped_column(String(50))
    body: Mapped[str] = mapped_column(Text)
    meta: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)

class Timecard(Base):
    __tablename__ = "timecards"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    clock_out_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    worked_minutes: Mapped[int] = mapped_column(default=0)
    break_minutes: Mapped[int] = mapped_column(default=0)
    memo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    
    type: Mapped[str] = mapped_column(String(50), default="clock_out")
    mode: Mapped[Optional[str]] = mapped_column(String(50), default="current", nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(default=now_jst_naive, nullable=True)
    for_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    fields: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

class Routine(Base):
    __tablename__ = "routines"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    condition: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    blockers: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    ai_priorities_adopted: Mapped[Optional[List[int]]] = mapped_column(JSON, nullable=True)

class ReferenceMaterial(Base):
    __tablename__ = "reference_materials"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    shot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("shots.id", ondelete="CASCADE"), nullable=True, index=True)
    task_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(50))  # image / video / url / memo
    file_path: Mapped[str] = mapped_column(Text)  # file path or url
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)


class ProjectColumnSetting(Base):
    __tablename__ = "project_column_settings"
    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"),
                        nullable=False, index=True)
    field_key = Column(String(30), nullable=False)
    is_enabled = Column(Boolean(create_constraint=False), nullable=False,
                        default=True, server_default='1')
    display_order = Column(Integer, nullable=True)
    display_label = Column(String(50), nullable=True)
    __table_args__ = (
        UniqueConstraint("project_id", "field_key", name="uix_pcs_project_field"),
    )

class BugReport(Base):
    __tablename__ = "bug_reports"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    reporter_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    reporter_name: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(20), default="medium")
    page_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    operation_log: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=now_jst_naive, onupdate=now_jst_naive)


class AuditLog(Base):
    """構造化イベントログ (create/update/delete + error)"""
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, index=True)
    ts: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    actor_uid: Mapped[Optional[int]] = mapped_column(nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(100), index=True)
    target_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    target_id: Mapped[Optional[int]] = mapped_column(nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    level: Mapped[str] = mapped_column(String(10), default="info")


class AiInsight(Base):
    __tablename__ = "ai_insights"

    id = Column(Integer, primary_key=True, index=True)
    generated_at = Column(DateTime, default=now_jst_naive, nullable=False)
    insights_json = Column(Text, nullable=False)
    stats_summary_json = Column(Text, nullable=True)

class ConsensusRecord(Base):
    """cmd_816 ②: 合意の記録(誰が誰へ・何の件・過程の状態・条件・日時・記録者)。
    task / assigned_to には触れぬ追加の表。task・user への参照は素の整数(FK無し・既存行/削除に依存せぬ)。
    状態: proposed(打診中) / conditional(条件付き) / accepted(承諾) / declined(辞退) / withdrawn(取り下げ) / confirmed(確定・cmd_817)。"""
    __tablename__ = "consensus_records"
    __table_args__ = (
        UniqueConstraint('source', 'client_request_id', name='uq_consensus_source_client_request'),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    subject: Mapped[str] = mapped_column(Text)  # 何の件(自由記述)
    project_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    from_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # 誰が(打診・依頼する側)
    to_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)    # 誰へ(打診される側)
    status: Mapped[str] = mapped_column(String(20), default="proposed", index=True)
    condition_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # 条件の文言(条件付きの時)
    proposed_at: Mapped[datetime] = mapped_column(default=now_jst_naive)         # 打診した日時
    responded_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)      # 直近の回答(承諾/条件付き/辞退)の日時
    recorded_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # 記録者(実在の利用者 id)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, default="manual")  # manual | casper | …(呼び手の名乗り)
    client_request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # 冪等の鍵: (source, client_request_id) で一意
    source_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # 出典の参照(会議室の発言 id 等・自由記述)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    # cmd_817: 打診の種別・回答の期限・名義・PM の承認の印・確定の印(いずれも後付けの列・既存行は NULL)
    kind: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, index=True)  # 打診の種別(当面 assignment=担当の打診・拡張可の短い語)
    response_due_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)          # 回答の期限
    from_label: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)       # 打診の名義(例 "Casper")・利用者行を持たぬ名義用
    approved_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)          # PM の承認(誰が)
    approved_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)              # PM の承認(いつ)
    confirmed_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)         # 確定の一押し(誰が)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)             # 確定の一押し(いつ)

    history: Mapped[List["ConsensusRecordHistory"]] = relationship(
        "ConsensusRecordHistory", back_populates="record", cascade="all, delete-orphan",
        order_by="ConsensusRecordHistory.id",
    )


class ConsensusRecordHistory(Base):
    """cmd_816 ②: 合意の過程の履歴(いつ・誰が・どう動かしたか)。追記のみ。"""
    __tablename__ = "consensus_record_history"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("consensus_records.id", ondelete="CASCADE"), index=True)
    from_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # 作成時は NULL
    to_status: Mapped[str] = mapped_column(String(20))
    condition_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # その時点の条件の文言
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    changed_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    changed_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 動かした人(実在の利用者 id)
    change_source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    record: Mapped["ConsensusRecord"] = relationship("ConsensusRecord", back_populates="history")


class ProjectPost(Base):
    """cmd_818 ①②: 案件単位の人の投稿(追加のみの新表・既存の表/行/口は不変)。
    人が案件(任意で task・カット)に自由に書く投稿と、shot に紐付かぬ FB(kind=fb)の受け皿。
    案件・task・shot・利用者への参照は素の整数(FK無し・既存行/削除に依存せぬ)。名義(from_label)は合意記録・リテイクと同じ流儀で、
    記録者(posted_by)は実在の人のまま。閲覧は殿の裁定2(当事者・記録者・案件 PM 以上)に合わせる(routers/project_posts.py)。"""
    __tablename__ = "project_posts"
    __table_args__ = (
        UniqueConstraint('source', 'client_request_id', name='uq_project_post_source_client_request'),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    task_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    shot_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    parent_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # 返信の親(同じ案件の投稿)
    kind: Mapped[str] = mapped_column(String(50), default="comment", index=True)           # comment | fb | decision | …(小文字の短い語)
    body: Mapped[str] = mapped_column(Text)
    title: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)                # cmd_820 (b): 題・要旨(任意)。既存表ゆえ db_auto_migrate の ALTER が必須
    from_label: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)           # 名義(例 Casper)。利用者行は作らぬ
    posted_by: Mapped[int] = mapped_column(Integer, index=True)                             # 記録者(実在の利用者 id・名義が Casper でも人)
    to_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)   # 宛先(当事者・任意)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, default="manual")  # manual | casper | client_fb | …
    client_request_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)   # 冪等の鍵: (source, client_request_id) で一意
    source_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # --- kind=fb(shot に紐付かぬ先方FB・1 FB=1 カード)用。Retake の同名欄と揃える(全て任意) ---
    client_fb_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    reference_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    video_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    thumbnail_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attachments: Mapped[Optional[str]] = mapped_column(Text, nullable=True)                 # JSON文字列(参照のみ・本体は持たぬ)
    received_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    # --- cmd_822 ①: 球の所在(worker|internal_review|client・NULL=不明)。最後の変更者・時刻のみ(履歴は持たぬ)。素の整数・FKなし ---
    ball: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ball_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ball_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)


class ProjectRoom(Base):
    """cmd_820 (a)/§1: 案件と外部の部屋(Chatwork/Slack/Discord 等)の対応(所在=種類+id のみ・本文は持たぬ・FK なし)。"""
    __tablename__ = "project_rooms"
    __table_args__ = (
        Index("uq_project_rooms_project_kind_room", "project_id", "room_kind", "room_id", unique=True),
        Index("ix_project_rooms_kind_room", "room_kind", "room_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    room_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    room_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)


class ProjectPostRead(Base):
    """cmd_820 (c)/§11: 人×案件に最終既読の投稿 id を 1 行(FK なし)。"""
    __tablename__ = "project_post_reads"
    __table_args__ = (Index("uq_project_post_reads_user_project", "user_id", "project_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    last_read_post_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_read_at: Mapped[datetime] = mapped_column(nullable=False, default=now_jst_naive)
    updated_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)


class ProjectPostFile(Base):
    """cmd_820 (c)/§12: 案件投稿の添付の本体の台帳(旗 PROJECT_POST_FILES_ENABLED=off の間は行は作られぬ)。本体は /static の外・uuid 名。"""
    __tablename__ = "project_post_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    stored_name: Mapped[str] = mapped_column(String(64), nullable=False)
    original_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_by: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=now_jst_naive)


class TaskAssigneeHistory(Base):
    """cmd_820 (e)/§21: task の担当変更の履歴(既存行なし・以後の変更のみ・FK なし=task/user の削除に依存せぬ)。"""
    __tablename__ = "task_assignee_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    old_assigned_to: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    new_assigned_to: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    changed_at: Mapped[datetime] = mapped_column(default=now_jst_naive, index=True)
    changed_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    change_source: Mapped[str] = mapped_column(String(50), nullable=False, default="manual")
    ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
