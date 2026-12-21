
import sqlite3
import os
import sys

# --- cmd_820: 新しい表・列の DDL(定数化=試験が import して create_all の形と一致を確かめる・check_and_migrate_db は import で走らぬ) ---
PROJECT_ROOMS_DDL = [
    """CREATE TABLE IF NOT EXISTS project_rooms (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        room_kind VARCHAR(20) NOT NULL,
        room_id VARCHAR(128) NOT NULL,
        display_name VARCHAR(100),
        created_by INTEGER NOT NULL,
        created_at DATETIME NOT NULL,
        updated_at DATETIME
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_project_rooms_project_kind_room ON project_rooms(project_id, room_kind, room_id)",
    "CREATE INDEX IF NOT EXISTS ix_project_rooms_project_id ON project_rooms(project_id)",
    "CREATE INDEX IF NOT EXISTS ix_project_rooms_created_by ON project_rooms(created_by)",
    "CREATE INDEX IF NOT EXISTS ix_project_rooms_kind_room ON project_rooms(room_kind, room_id)",
]
PROJECT_POST_READS_DDL = [
    """CREATE TABLE IF NOT EXISTS project_post_reads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL,
        last_read_post_id INTEGER NOT NULL,
        last_read_at DATETIME NOT NULL,
        updated_at DATETIME
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_project_post_reads_user_project ON project_post_reads(user_id, project_id)",
    "CREATE INDEX IF NOT EXISTS ix_project_post_reads_user_id ON project_post_reads(user_id)",
]
PROJECT_POST_FILES_DDL = [
    """CREATE TABLE IF NOT EXISTS project_post_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL,
        stored_name VARCHAR(64) NOT NULL,
        original_name VARCHAR(255),
        content_type VARCHAR(100),
        size_bytes INTEGER NOT NULL,
        sha256 VARCHAR(64),
        created_by INTEGER NOT NULL,
        created_at DATETIME NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_project_post_files_post_id ON project_post_files(post_id)",
    "CREATE INDEX IF NOT EXISTS ix_project_post_files_project_id ON project_post_files(project_id)",
]
TASK_ASSIGNEE_HISTORY_DDL = [
    """CREATE TABLE IF NOT EXISTS task_assignee_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        old_assigned_to INTEGER,
        new_assigned_to INTEGER,
        changed_at DATETIME NOT NULL,
        changed_by INTEGER,
        change_source VARCHAR(50) NOT NULL,
        ref VARCHAR(255)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_task_assignee_history_task_id ON task_assignee_history(task_id)",
    "CREATE INDEX IF NOT EXISTS ix_task_assignee_history_changed_at ON task_assignee_history(changed_at)",
]
# project_posts の双子 CREATE(818 の表は create_all のみだった。新規 DB/別経路でも欠けぬよう揃える。title 列は 820 で追加)
PROJECT_POSTS_DDL = [
    """CREATE TABLE IF NOT EXISTS project_posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL,
        task_id INTEGER,
        shot_id INTEGER,
        parent_id INTEGER,
        kind VARCHAR(50) NOT NULL,
        body TEXT NOT NULL,
        title VARCHAR(120),
        from_label VARCHAR(100),
        posted_by INTEGER NOT NULL,
        to_user_id INTEGER,
        source VARCHAR(50),
        client_request_id VARCHAR(255),
        source_ref VARCHAR(255),
        client_fb_ref VARCHAR(255),
        reference_url TEXT,
        video_url TEXT,
        thumbnail_url TEXT,
        attachments TEXT,
        received_at DATETIME,
        created_at DATETIME NOT NULL,
        updated_at DATETIME,
        ball VARCHAR(20),
        ball_by INTEGER,
        ball_at DATETIME,
        CONSTRAINT uq_project_post_source_client_request UNIQUE (source, client_request_id)
    )""",
] + [f"CREATE INDEX IF NOT EXISTS ix_project_posts_{c} ON project_posts({c})"
     for c in ("project_id", "task_id", "shot_id", "parent_id", "kind", "posted_by", "to_user_id", "client_fb_ref", "created_at", "id")]
# 既存表への列追加(NULL 可・FK なし・既存行は NULL のまま): (表, 列, DDL)
CMD820_ADD_COLUMNS = [
    ("project_posts", "title", "VARCHAR(120)"),
    ("decisions", "source", "VARCHAR(50)"),
    ("decisions", "source_ref", "VARCHAR(255)"),
    ("decisions", "client_request_id", "VARCHAR(255)"),
    ("decisions", "recorded_by", "INTEGER"),
    ("decisions", "created_at", "DATETIME"),
]


def _migrate_cmd820(cursor):
    """cmd_820 の表・列(追加のみ・FK なし・既存行不変・冪等)。順序: ①表(IF NOT EXISTS) ②既存表への欠け列の ALTER ③索引。
    索引は列が揃ってから張る(古い形の表に無い列への索引で全体が落ちぬよう、1 本ずつ失敗を飛ばす)。"""
    index_stmts = []
    for ddl_list in (PROJECT_ROOMS_DDL, PROJECT_POST_READS_DDL, PROJECT_POST_FILES_DDL, TASK_ASSIGNEE_HISTORY_DDL, PROJECT_POSTS_DDL):
        for stmt in ddl_list:
            if "INDEX" in stmt.split("(")[0].upper():
                index_stmts.append(stmt)
            else:
                cursor.execute(stmt)
    for table, col, ddl in CMD820_ADD_COLUMNS:
        cursor.execute(f"PRAGMA table_info({table})")
        cols = {row[1] for row in cursor.fetchall()}
        if cols and col not in cols:          # cols が空=表が無い(create_all が後で作る)ゆえ ALTER せぬ
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    cursor.execute("PRAGMA table_info(decisions)")
    if cursor.fetchall():
        index_stmts.append("CREATE UNIQUE INDEX IF NOT EXISTS uq_decisions_source_client_request ON decisions(source, client_request_id)")
    for stmt in index_stmts:
        try:
            cursor.execute(stmt)
        except sqlite3.OperationalError as e:
            print(f"cmd_820: 索引の作成を飛ばしました({e}): {stmt[:80]}")


# cmd_822: 球の所在(retakes/project_posts/deliveries)・Delivery の版/asset/出荷日。全て NULL 可・FK なし・DEFAULT なし・既存行不変(バックフィルせぬ)。
CMD822_ADD_COLUMNS = [
    ("retakes",       "ball",       "VARCHAR(20)"),
    ("retakes",       "ball_by",    "INTEGER"),
    ("retakes",       "ball_at",    "DATETIME"),
    ("project_posts", "ball",       "VARCHAR(20)"),
    ("project_posts", "ball_by",    "INTEGER"),
    ("project_posts", "ball_at",    "DATETIME"),
    ("deliveries",    "ball",       "VARCHAR(20)"),
    ("deliveries",    "ball_by",    "INTEGER"),
    ("deliveries",    "ball_at",    "DATETIME"),
    ("deliveries",    "version",    "VARCHAR(50)"),
    ("deliveries",    "asset_id",   "INTEGER"),
    ("deliveries",    "shipped_at", "DATETIME"),
]


def _migrate_cmd822(cursor):
    """cmd_822 の追加列(冪等)。表が無い(PRAGMA が空)なら ALTER せぬ(create_all が後で揃える)。1 列の失敗は明記して続ける。"""
    for table, col, ddl in CMD822_ADD_COLUMNS:
        cursor.execute(f"PRAGMA table_info({table})")
        cols = {row[1] for row in cursor.fetchall()}
        if cols and col not in cols:
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:
                print(f"cmd_822: 列の追加に失敗しました({table}.{col}: {e})")


def check_and_migrate_db():
    # データベースファイルのパス
    db_path = os.path.join(os.path.dirname(__file__), 'project_management.db')

    if not os.path.exists(db_path):
        print(f"データベースファイルが見つかりません: {db_path} (新規作成されるため問題ありません)")
        return

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # tasksテーブルの既存のカラムを確認
        cursor.execute("PRAGMA table_info(tasks)")
        task_columns = [row[1] for row in cursor.fetchall()]
        
        # phasesカラムが存在しない場合のみ追加
        if 'phases' not in task_columns:
            print("phasesカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE tasks ADD COLUMN phases JSON")
            conn.commit()
            print("phasesカラムを追加しました。")
            
        if 'deliverables' not in task_columns:
            print("deliverablesカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE tasks ADD COLUMN deliverables TEXT")
            conn.commit()
            print("deliverablesカラムを追加しました。")

        if 'check_items' not in task_columns:
            print("check_itemsカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE tasks ADD COLUMN check_items JSON")
            conn.commit()
            print("check_itemsカラムを追加しました。")

        if 'thread_id' not in task_columns:
            print("thread_idカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE tasks ADD COLUMN thread_id INTEGER")
            conn.commit()
            print("thread_idカラムを追加しました。")
            
        # projectsテーブルの既存のカラムを確認
        cursor.execute("PRAGMA table_info(projects)")
        project_columns = [row[1] for row in cursor.fetchall()]
        
        if 'client_ref' not in project_columns:
            print("client_refカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE projects ADD COLUMN client_ref VARCHAR(255)")
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_projects_client_ref ON projects(client_ref)")
            conn.commit()
            print("client_refカラムを追加しました。")

        # cmd_817 R50: フェーズの印(追加のみ・既存行は NULL)
        if 'phase' not in project_columns:
            print("phaseカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE projects ADD COLUMN phase VARCHAR(50)")
            conn.commit()
            print("phaseカラムを追加しました。")

        # notesテーブルの既存のカラムを確認
        cursor.execute("PRAGMA table_info(notes)")
        note_columns = [row[1] for row in cursor.fetchall()]
        
        if 'audio_urls' not in note_columns:
            print("audio_urlsカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE notes ADD COLUMN audio_urls JSON")
            conn.commit()
            print("audio_urlsカラムを追加しました。")
            
        if 'audio_positions' not in note_columns:
            print("audio_positionsカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE notes ADD COLUMN audio_positions JSON")
            conn.commit()
            print("audio_positionsカラムを追加しました。")

        # meetingsテーブル: 議事録生成の所要時間(秒)
        cursor.execute("PRAGMA table_info(meetings)")
        meeting_columns = [row[1] for row in cursor.fetchall()]
        if 'analysis_seconds' not in meeting_columns:
            print("analysis_secondsカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN analysis_seconds INTEGER")
            conn.commit()
            print("analysis_secondsカラムを追加しました。")

        # meetingsテーブル: 議事録AIエージェント連携用
        if 'analysis_backend' not in meeting_columns:
            print("analysis_backendカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN analysis_backend VARCHAR(20)")
            conn.commit()
            print("analysis_backendカラムを追加しました。")

        if 'agent_dispatched_at' not in meeting_columns:
            print("agent_dispatched_atカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN agent_dispatched_at DATETIME")
            conn.commit()
            print("agent_dispatched_atカラムを追加しました。")

        if 'analysis_progress' not in meeting_columns:
            print("analysis_progressカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN analysis_progress INTEGER")
            conn.commit()
            print("analysis_progressカラムを追加しました。")

        # decisionsテーブルのshot_id / task_idカラム確認・追加
        cursor.execute("PRAGMA table_info(decisions)")
        decision_columns = [row[1] for row in cursor.fetchall()]
        if 'shot_id' not in decision_columns:
            print("decisions: shot_idカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE decisions ADD COLUMN shot_id INTEGER REFERENCES shots(id) ON DELETE SET NULL")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_shot ON decisions(shot_id)")
            conn.commit()
            print("decisions: shot_idカラムを追加しました。")
        if 'task_id' not in decision_columns:
            print("decisions: task_idカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE decisions ADD COLUMN task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_task ON decisions(task_id)")
            conn.commit()
            print("decisions: task_idカラムを追加しました。")



        # usersテーブルの既存のカラムを確認
        cursor.execute("PRAGMA table_info(users)")
        user_columns = [row[1] for row in cursor.fetchall()]

        if 'furigana' not in user_columns:
            print("furiganaカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE users ADD COLUMN furigana VARCHAR(255)")
            conn.commit()
            print("furiganaカラムを追加しました。")

        if 'can_register_client_fb' not in user_columns:
            # cmd_815 R13: 先方FB登録役の権(ALTER ADD COLUMN のみ・定数 DEFAULT 0・FK無し・既存行は 0 になる)
            print("can_register_client_fb カラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE users ADD COLUMN can_register_client_fb INTEGER DEFAULT 0")
            conn.commit()
            print("can_register_client_fb カラムを追加しました。")

        if 'language' not in user_columns:
            print("languageカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE users ADD COLUMN language VARCHAR(50)")
            conn.commit()
            print("languageカラムを追加しました。")

        # user_google_tokensテーブルの既存のカラムを確認
        cursor.execute("PRAGMA table_info(user_google_tokens)")
        token_columns = [row[1] for row in cursor.fetchall()]
        
        if 'calendar_id' not in token_columns:
            print("calendar_idカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE user_google_tokens ADD COLUMN calendar_id VARCHAR(255)")
            conn.commit()
            print("calendar_idカラムを追加しました。")
        
        # meetingsテーブルの既存のカラムを確認
        cursor.execute("PRAGMA table_info(meetings)")
        meeting_columns = [row[1] for row in cursor.fetchall()]

        if 'status' not in meeting_columns:
            print("statusカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN status VARCHAR(50) DEFAULT 'pending'")
            conn.commit()
            print("statusカラムを追加しました。")
            
            # 既に内容があるものは「完了」に更新（マイグレーション時のみ）
            print("既存のデータのステータスを更新しています...")
            cursor.execute("UPDATE meetings SET status = 'completed' WHERE transcript IS NOT NULL AND (status IS NULL OR status = 'pending')")
            conn.commit()
            print("既存のデータのステータスを更新しました。")
        
        # meetings.date の index（日付範囲での絞り込み用）。名前は models.py の index=True 由来 ix_meetings_date と揃える
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_meetings_date ON meetings(date)")
        conn.commit()

        # version_groupカラムが存在しない場合のみ追加
        if 'version_group' not in meeting_columns:
            print("version_groupカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN version_group VARCHAR(255)")
            conn.commit()
            print("version_groupカラムを追加しました。")

        # uuidカラムが存在しない場合のみ追加
        if 'uuid' not in meeting_columns:
            print("uuidカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE meetings ADD COLUMN uuid VARCHAR(36)")
            conn.commit()
            print("uuidカラムを追加しました。")

        # 既存データのステータス不整合を修正（transcriptがあるのにpendingになっているもの、
        # またはマイグレーションの順序で更新が漏れたものへの対応）
        cursor.execute("UPDATE meetings SET status = 'completed' WHERE transcript IS NOT NULL AND status = 'pending'")
        conn.commit()

        # chat_messagesテーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id VARCHAR(255),
                role VARCHAR(50),
                content TEXT,
                user_id INTEGER,
                created_at DATETIME,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation_id ON chat_messages(conversation_id)")
        conn.commit()
        print("chat_messagesテーブルを確認・作成しました。")

        # knowledge_itemsテーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title VARCHAR(255),
                project_id INTEGER,
                file_name VARCHAR(255),
                file_path TEXT,
                file_type VARCHAR(50),
                status VARCHAR(50),
                summary TEXT,
                content_text TEXT,
                metadata_json JSON,
                created_by INTEGER,
                created_at DATETIME,
                updated_at DATETIME,
                FOREIGN KEY(project_id) REFERENCES projects(id),
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)
        
        # knowledge_tagsテーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                knowledge_item_id INTEGER,
                name VARCHAR(100),
                FOREIGN KEY(knowledge_item_id) REFERENCES knowledge_items(id)
            )
        """)
        conn.commit()
        print("knowledge_items/tagsテーブルを確認・作成しました。")

        # shotsテーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL,
                seq_code VARCHAR(50) NOT NULL,
                shot_code VARCHAR(50) NOT NULL,
                display_order INTEGER DEFAULT 0,
                status VARCHAR(50) DEFAULT 'planning',
                thumbnail_url TEXT,
                description TEXT,
                created_at DATETIME,
                updated_at DATETIME,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
                UNIQUE(project_id, seq_code, shot_code)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_shots_project ON shots(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_shots_seq ON shots(project_id, seq_code)")
        conn.commit()
        print("shotsテーブルを確認・作成しました。")

        # tasksテーブルにshot_idカラムが存在するか確認して追加
        if 'shot_id' not in task_columns:
            print("shot_idカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE tasks ADD COLUMN shot_id INTEGER REFERENCES shots(id) ON DELETE SET NULL")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_shot ON tasks(shot_id)")
            conn.commit()
            print("shot_idカラムを追加しました。")
        
        # tasksテーブルにcompleted_atカラムが存在するか確認して追加
        if 'completed_at' not in task_columns:
            print("completed_atカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE tasks ADD COLUMN completed_at DATETIME")
            conn.commit()
            print("completed_atカラムを追加しました。")
            
        # 既存の完了タスクの completed_at を履歴データからバックフィル（LOWERで大文字小文字を許容）
        print("既存の完了タスクの completed_at を履歴データからバックフィルしています...")
        cursor.execute("""
            UPDATE tasks
            SET completed_at = (
                SELECT MIN(changed_at)
                FROM task_status_history
                WHERE task_status_history.task_id = tasks.id
                  AND LOWER(task_status_history.status) = 'deliver'
            )
            WHERE LOWER(status) = 'deliver' AND completed_at IS NULL
        """)
        conn.commit()
        print("completed_atのバックフィルを完了しました。")

        # task_due_date_historyテーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS task_due_date_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                old_due_date DATETIME,
                new_due_date DATETIME,
                changed_at DATETIME NOT NULL,
                changed_by INTEGER,
                change_source VARCHAR(50) NOT NULL DEFAULT 'manual',
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                FOREIGN KEY(changed_by) REFERENCES users(id) ON DELETE SET NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_due_date_history_task_id ON task_due_date_history(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_due_date_history_changed_at ON task_due_date_history(changed_at)")
        conn.commit()
        print("task_due_date_historyテーブルを確認・作成しました。")

        # === task_status_redesign_v2: 旧19体系 → 新9体系への集約（冪等） ===
        # 有効9値: wt/mk/wip/qc/qc_fb/ap/client_ap/deliver/omit
        # SQLAlchemy Enum は NAME(大文字)で保存するため LOWER 照合し大文字 NAME を書き込む。
        _v2_collapse = {
            'modeling': 'WIP', 'lookdev': 'WIP', 'caching': 'WIP', 'rig': 'WIP', 'facial': 'WIP',
            'v1qc': 'QC', 'dir_wt': 'QC',
            'ap_fb': 'QC_FB', 'dir_fb': 'QC_FB', 'fix': 'CLIENT_AP',
            'dir_ap': 'AP',
        }
        _case = ("CASE " + " ".join(f"WHEN LOWER(status)='{k}' THEN '{v}'" for k, v in _v2_collapse.items())
                 + " ELSE status END")
        _in_list = ",".join(f"'{k}'" for k in _v2_collapse)
        try:
            cursor.execute(f"UPDATE tasks SET status = {_case} WHERE LOWER(status) IN ({_in_list})")
            cursor.execute(f"UPDATE task_status_history SET status = {_case} WHERE LOWER(status) IN ({_in_list})")
            # 廃止された中間 shot ステータス 'approved' → in_progress（§6）
            cursor.execute("UPDATE shots SET status = 'in_progress' WHERE LOWER(status) = 'approved'")
            # completed_at バックフィルを完了カテゴリ {ap, client_ap, deliver} へ拡張
            cursor.execute("""
                UPDATE tasks
                SET completed_at = (
                    SELECT MIN(changed_at)
                    FROM task_status_history h
                    WHERE h.task_id = tasks.id
                      AND LOWER(h.status) IN ('ap', 'client_ap', 'deliver')
                )
                WHERE LOWER(status) IN ('ap', 'client_ap', 'deliver') AND completed_at IS NULL
            """)
            conn.commit()
            print("task_status_redesign_v2: 旧19→新9集約・shots.approved廃止・completed_at拡張を完了しました。")
        except sqlite3.Error as _v2err:
            print(f"警告: task_status_redesign_v2 集約中にエラー（続行します）: {_v2err}")

        # === task_status_redesign_v2: OMIT -> COMPLETED 移行 (Omit復活に伴いコメントアウト) ===
        # try:
        #     cursor.execute("UPDATE tasks SET status = 'COMPLETED' WHERE LOWER(status) = 'omit'")
        #     cursor.execute("UPDATE task_status_history SET status = 'COMPLETED' WHERE LOWER(status) = 'omit'")
        #     conn.commit()
        #     print("db_auto_migrate: OMIT -> COMPLETED 移行を完了しました。")
        # except sqlite3.Error as omit_err:
        #     print(f"警告: OMIT -> COMPLETED 移行中にエラー（続行します）: {omit_err}")

        # eventsテーブルにuser_idsカラムが存在するか確認して追加
        cursor.execute("PRAGMA table_info(events)")
        event_columns = [row[1] for row in cursor.fetchall()]
        if 'user_ids' not in event_columns:
            print("eventsテーブルにuser_idsカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE events ADD COLUMN user_ids JSON")
            conn.commit()
            print("eventsテーブルにuser_idsカラムを追加しました。")

        # eventsテーブルの定例規則カラム(recurrence_rule): nullable で後付け(SQLiteの縛り)
        if 'recurrence_rule' not in event_columns:
            print("eventsテーブルにrecurrence_ruleカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE events ADD COLUMN recurrence_rule VARCHAR")
            conn.commit()
            print("eventsテーブルにrecurrence_ruleカラムを追加しました。")

        # user_personal_calendarsテーブルのevents_sync_tokenカラム確認・追加
        cursor.execute("PRAGMA table_info(user_personal_calendars)")
        upc_columns = [row[1] for row in cursor.fetchall()]
        if upc_columns and 'events_sync_token' not in upc_columns:
            print("user_personal_calendars: events_sync_token カラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE user_personal_calendars ADD COLUMN events_sync_token TEXT")
            conn.commit()
            print("user_personal_calendars: events_sync_token カラムを追加しました。")

        # retakesテーブルのupdated_at / status_changed_byカラム確認・追加
        cursor.execute("PRAGMA table_info(retakes)")
        retake_cols = [row[1] for row in cursor.fetchall()]
        if retake_cols:
            if 'updated_at' not in retake_cols:
                print("retakes: updated_at カラムが見つかりません。追加しています...")
                cursor.execute("ALTER TABLE retakes ADD COLUMN updated_at DATETIME")
                conn.commit()
                print("retakes: updated_at カラムを追加しました。")
            if 'status_changed_by' not in retake_cols:
                print("retakes: status_changed_by カラムが見つかりません。追加しています...")
                cursor.execute("ALTER TABLE retakes ADD COLUMN status_changed_by INTEGER REFERENCES users(id)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_retakes_status_changed_by ON retakes(status_changed_by)")
                conn.commit()
                print("retakes: status_changed_by カラムを追加しました。")

        # cmd_809 R02: retakes 契約列の追加(ALTER TABLE ADD COLUMN のみ・NULL可・FKは書かぬ・既存行は温存)
        if retake_cols:
            retake_contract_cols = [
                ("client_request_id", "VARCHAR(255)"),
                ("source", "VARCHAR(50) DEFAULT 'internal_qc'"),
                ("client_fb_ref", "VARCHAR(255)"),
                ("task_id", "INTEGER"),
                ("task_missing_reason", "VARCHAR(255)"),
                ("asset_id", "INTEGER"),
                ("asset_missing_reason", "VARCHAR(255)"),
                ("reference_url", "TEXT"),
                ("attachments", "TEXT"),
                ("received_at", "DATETIME"),
                ("thread_id", "VARCHAR(64)"),
                ("message_id", "VARCHAR(64)"),
                ("closed_at", "DATETIME"),
                ("closed_by", "INTEGER"),
                ("closed_reason", "VARCHAR(50)"),
                ("introduced_by", "INTEGER"),
                ("acknowledged_at", "DATETIME"),  # cmd_815 R07
                ("acknowledged_by", "INTEGER"),   # cmd_815 R07
                ("video_url", "TEXT"),            # cmd_817 ⑦
                ("thumbnail_url", "TEXT"),        # cmd_817 ⑦
                ("from_label", "VARCHAR(100)"),   # cmd_818 ③: 名義(NULL=名義なし・既存行不変・FKなし)
            ]
            cursor.execute("PRAGMA table_info(retakes)")
            existing_retake_cols = {row[1] for row in cursor.fetchall()}
            for col_name, col_def in retake_contract_cols:
                if col_name not in existing_retake_cols:
                    print(f"retakes: {col_name} カラムが見つかりません。追加しています...")
                    cursor.execute(f"ALTER TABLE retakes ADD COLUMN {col_name} {col_def}")
                    conn.commit()
                    print(f"retakes: {col_name} カラムを追加しました。")
            # 冪等の鍵。SQLite の一意索引は NULL を複数許すので既存行(NULL)は壊れない
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_retakes_source_client_request ON retakes(source, client_request_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_retakes_client_fb_ref ON retakes(client_fb_ref)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_retakes_task_id ON retakes(task_id)")
            conn.commit()

        # cmd_809 R06: retake_timecodes の行ごとの対応結果列(ALTER ADD COLUMN のみ・NULL可・FKなし)
        cursor.execute("PRAGMA table_info(retake_timecodes)")
        rtc_cols = {row[1] for row in cursor.fetchall()}
        if rtc_cols:
            for col_name, col_def in [
                ("resolution_status", "VARCHAR(20)"),
                ("resolution_reason", "TEXT"),
                ("resolved_at", "DATETIME"),
                ("resolved_by", "INTEGER"),
            ]:
                if col_name not in rtc_cols:
                    print(f"retake_timecodes: {col_name} カラムを追加しています...")
                    cursor.execute(f"ALTER TABLE retake_timecodes ADD COLUMN {col_name} {col_def}")
                    conn.commit()

        # --- Score Related Tables ---
        
        # score_user_roles
        cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='score_user_roles'")
        table_info = cursor.fetchone()
        if table_info:
            sql_def = table_info[0]
            if "UNIQUE(user_id,project_id,role)" in sql_def.replace(" ", ""):
                print("score_user_roles: 古い3列一意制約(user_id, project_id, role)を検出しました。2列一意制約(user_id, project_id)に移行します...")
                cursor.execute("ALTER TABLE score_user_roles RENAME TO score_user_roles_old")
                cursor.execute("""
                    CREATE TABLE score_user_roles (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        project_id INTEGER NOT NULL,
                        role VARCHAR(50) NOT NULL,
                        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                        FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
                        UNIQUE(user_id, project_id)
                    )
                """)
                cursor.execute("""
                    INSERT INTO score_user_roles (id, user_id, project_id, role)
                    SELECT id, user_id, project_id, role FROM score_user_roles_old
                """)
                cursor.execute("DROP TABLE score_user_roles_old")
                conn.commit()
                print("score_user_roles: 2列一意制約(user_id, project_id)への移行が完了しました。")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS score_user_roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                project_id INTEGER NOT NULL,
                role VARCHAR(50) NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
                UNIQUE(user_id, project_id)
            )
        """)
        
        # retakes
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS retakes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shot_id INTEGER NOT NULL,
                overall_comment TEXT,
                status VARCHAR(50) DEFAULT 'open',
                priority VARCHAR(50),
                deadline DATETIME,
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(shot_id) REFERENCES shots(id) ON DELETE CASCADE,
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)
        
        # retake_timecodes
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS retake_timecodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                retake_id INTEGER NOT NULL,
                timecode VARCHAR(20),
                comment TEXT,
                FOREIGN KEY(retake_id) REFERENCES retakes(id) ON DELETE CASCADE
            )
        """)
        
        # change_requests
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS change_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shot_id INTEGER,
                task_id INTEGER,
                type VARCHAR(50),
                proposed_value TEXT,
                reason TEXT,
                status VARCHAR(50) DEFAULT 'pending',
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(shot_id) REFERENCES shots(id),
                FOREIGN KEY(task_id) REFERENCES tasks(id),
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)
        
        # troubles
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS troubles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shot_id INTEGER NOT NULL,
                category VARCHAR(50),
                description TEXT NOT NULL,
                severity VARCHAR(50),
                status VARCHAR(50) DEFAULT 'open',
                assigned_to INTEGER,
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(shot_id) REFERENCES shots(id),
                FOREIGN KEY(assigned_to) REFERENCES users(id),
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)
        
        # look_distributions
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS look_distributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shot_ids JSON,
                look_dev_id INTEGER,
                status VARCHAR(50) DEFAULT 'pending',
                assigned_to INTEGER NOT NULL,
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(assigned_to) REFERENCES users(id),
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)
        
        # user_messages
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id VARCHAR(100),
                shot_id INTEGER,
                body TEXT NOT NULL,
                author_id INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(shot_id) REFERENCES shots(id),
                FOREIGN KEY(author_id) REFERENCES users(id)
            )
        """)
        
        # notifications
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_id INTEGER NOT NULL,
                title VARCHAR(255),
                type VARCHAR(50),
                body TEXT NOT NULL,
                meta JSON,
                is_read BOOLEAN DEFAULT 0,
                created_at DATETIME,
                FOREIGN KEY(recipient_id) REFERENCES users(id)
            )
        """)
        
        # notifications の既存のカラムを確認・追加
        cursor.execute("PRAGMA table_info(notifications)")
        notif_columns = [row[1] for row in cursor.fetchall()]
        if 'title' not in notif_columns:
            print("titleカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE notifications ADD COLUMN title VARCHAR(255)")
            conn.commit()
            print("titleカラムを追加しました。")
        if 'meta' not in notif_columns:
            print("metaカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE notifications ADD COLUMN meta JSON")
            conn.commit()
            print("metaカラムを追加しました。")
        
        # timecards
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS timecards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                date DATETIME,
                clock_out_at DATETIME,
                worked_minutes INTEGER DEFAULT 0,
                break_minutes INTEGER DEFAULT 0,
                memo TEXT,
                type VARCHAR(50) DEFAULT 'clock_out',
                mode VARCHAR(50) DEFAULT 'current',
                created_at DATETIME,
                submitted_at DATETIME,
                for_date VARCHAR(10),
                fields JSON,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)
        
        # routines
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS routines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                date DATETIME,
                condition VARCHAR(50),
                blockers JSON,
                ai_priorities_adopted JSON,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)
        
        # look_distributions の既存のカラムを確認・追加
        cursor.execute("PRAGMA table_info(look_distributions)")
        look_columns = [row[1] for row in cursor.fetchall()]
        if 'estimated_hours' not in look_columns:
            print("estimated_hoursカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE look_distributions ADD COLUMN estimated_hours INTEGER")
        if 'result_asset_id' not in look_columns:
            print("result_asset_idカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE look_distributions ADD COLUMN result_asset_id INTEGER")
        if 'notes' not in look_columns:
            print("notesカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE look_distributions ADD COLUMN notes TEXT")

        # user_messages の既存のカラムを確認・追加
        cursor.execute("PRAGMA table_info(user_messages)")
        msg_columns = [row[1] for row in cursor.fetchall()]
        if 'timecode' not in msg_columns:
            print("timecodeカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE user_messages ADD COLUMN timecode VARCHAR(20)")

        # timecards の既存のカラムを確認・追加
        cursor.execute("PRAGMA table_info(timecards)")
        tc_columns = [row[1] for row in cursor.fetchall()]
        tc_migrated = False
        if 'type' not in tc_columns:
            print("typeカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE timecards ADD COLUMN type VARCHAR(50) DEFAULT 'clock_out'")
            tc_migrated = True
        if 'mode' not in tc_columns:
            print("modeカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE timecards ADD COLUMN mode VARCHAR(50) DEFAULT 'current'")
            tc_migrated = True
        if 'created_at' not in tc_columns:
            print("created_atカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE timecards ADD COLUMN created_at DATETIME")
            tc_migrated = True
        if 'submitted_at' not in tc_columns:
            print("submitted_atカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE timecards ADD COLUMN submitted_at DATETIME")
            tc_migrated = True
        if 'for_date' not in tc_columns:
            print("for_dateカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE timecards ADD COLUMN for_date VARCHAR(10)")
            tc_migrated = True
        if 'fields' not in tc_columns:
            print("fieldsカラムが見つかりません。追加しています...")
            cursor.execute("ALTER TABLE timecards ADD COLUMN fields JSON")
            tc_migrated = True
            
        if tc_migrated:
            # 既存レコードのデフォルト値を初期化
            cursor.execute("UPDATE timecards SET type = 'clock_out' WHERE type IS NULL")
            cursor.execute("UPDATE timecards SET mode = 'current' WHERE mode IS NULL")
            cursor.execute("UPDATE timecards SET created_at = date WHERE created_at IS NULL")
            cursor.execute("UPDATE timecards SET submitted_at = COALESCE(clock_out_at, date) WHERE submitted_at IS NULL")
            cursor.execute("UPDATE timecards SET for_date = strftime('%Y-%m-%d', date) WHERE for_date IS NULL")
            conn.commit()
            print("timecards: 既存レコードのデフォルト値初期化を完了しました。")

        # assets.shot_id NOT NULL → NULL 許可移行（SQLite テーブル再構築）
        cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='assets'")
        _assets_tbl = cursor.fetchone()
        if _assets_tbl and "shot_id INTEGER NOT NULL" in _assets_tbl[0]:
            print("assets: shot_id NOT NULL を検出。NULL 許可テーブルへ再構築中...")
            cursor.execute("ALTER TABLE assets RENAME TO assets_old")
            cursor.execute("""
                CREATE TABLE assets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shot_id INTEGER,
                    task_id INTEGER,
                    version VARCHAR(50) NOT NULL,
                    file_path TEXT NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at DATETIME,
                    FOREIGN KEY(shot_id) REFERENCES shots(id) ON DELETE CASCADE,
                    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL,
                    FOREIGN KEY(created_by) REFERENCES users(id)
                )
            """)
            cursor.execute("""
                INSERT INTO assets (id, shot_id, task_id, version, file_path, created_by, created_at)
                SELECT id, shot_id, task_id, version, file_path, created_by, created_at FROM assets_old
            """)
            cursor.execute("DROP TABLE assets_old")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_assets_shot_id ON assets(shot_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_assets_task_id ON assets(task_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_assets_created_by ON assets(created_by)")
            conn.commit()
            print("assets: shot_id NULL 許可移行完了（既存データ保全済み）。")

        # assets テーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shot_id INTEGER,
                task_id INTEGER,
                version VARCHAR(50) NOT NULL,
                file_path TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(shot_id) REFERENCES shots(id) ON DELETE CASCADE,
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL,
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)

        # deliveries テーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                status VARCHAR(50) DEFAULT 'pending',
                qc_status VARCHAR(50),
                memo TEXT,
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)

        # direct_messages テーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id INTEGER,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                context_json JSON,
                created_at DATETIME,
                FOREIGN KEY(sender_id) REFERENCES users(id),
                FOREIGN KEY(recipient_id) REFERENCES users(id)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_direct_messages_thread ON direct_messages(thread_id)")

        # direct_messages.read_at カラムの追加（既読管理）
        cursor.execute("PRAGMA table_info(direct_messages)")
        dm_cols = [row[1] for row in cursor.fetchall()]
        if dm_cols and 'read_at' not in dm_cols:
            cursor.execute("ALTER TABLE direct_messages ADD COLUMN read_at DATETIME")
            conn.commit()

        # group_direct_messages テーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS group_direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id VARCHAR(100) NOT NULL,
                sender_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(sender_id) REFERENCES users(id)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_group_direct_messages_group ON group_direct_messages(group_id)")

        # reference_materials.shot_id NOT NULL → NULL 許可移行（SQLite テーブル再構築）
        cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='reference_materials'")
        _rm_tbl = cursor.fetchone()
        if _rm_tbl and "shot_id INTEGER NOT NULL" in _rm_tbl[0]:
            print("reference_materials: shot_id NOT NULL を検出。NULL 許可テーブルへ再構築中...")
            cursor.execute("ALTER TABLE reference_materials RENAME TO reference_materials_old")
            cursor.execute("""
                CREATE TABLE reference_materials (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shot_id INTEGER,
                    task_id INTEGER,
                    title VARCHAR(255) NOT NULL,
                    media_type VARCHAR(50) NOT NULL,
                    file_path TEXT NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at DATETIME,
                    FOREIGN KEY(shot_id) REFERENCES shots(id) ON DELETE CASCADE,
                    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL,
                    FOREIGN KEY(created_by) REFERENCES users(id)
                )
            """)
            cursor.execute("""
                INSERT INTO reference_materials (id, shot_id, task_id, title, media_type, file_path, created_by, created_at)
                SELECT id, shot_id, task_id, title, media_type, file_path, created_by, created_at FROM reference_materials_old
            """)
            cursor.execute("DROP TABLE reference_materials_old")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_reference_materials_shot ON reference_materials(shot_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_reference_materials_task ON reference_materials(task_id)")
            conn.commit()
            print("reference_materials: shot_id NULL 許可移行完了（既存データ保全済み）。")

        # reference_materials テーブルの作成
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS reference_materials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shot_id INTEGER,
                task_id INTEGER,
                title VARCHAR(255) NOT NULL,
                media_type VARCHAR(50) NOT NULL,
                file_path TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at DATETIME,
                FOREIGN KEY(shot_id) REFERENCES shots(id) ON DELETE CASCADE,
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL,
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reference_materials_shot ON reference_materials(shot_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reference_materials_task ON reference_materials(task_id)")

        # cmd_816 ②: 合意の記録(新表のみ・既存表/行は不変。FK は新表内の履歴→記録のみ)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS consensus_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                project_id INTEGER,
                task_id INTEGER,
                from_user_id INTEGER,
                to_user_id INTEGER,
                status VARCHAR(20) NOT NULL DEFAULT 'proposed',
                condition_text TEXT,
                proposed_at DATETIME,
                responded_at DATETIME,
                recorded_by INTEGER,
                source VARCHAR(50),
                client_request_id VARCHAR(255),
                source_ref VARCHAR(255),
                created_at DATETIME,
                updated_at DATETIME,
                kind VARCHAR(50),
                response_due_at DATETIME,
                from_label VARCHAR(100),
                approved_by INTEGER,
                approved_at DATETIME,
                confirmed_by INTEGER,
                confirmed_at DATETIME
            )
        """)
        # cmd_817: 816 で先に作られた表への列追加(追加のみ・既存行は NULL・FK なし)
        cursor.execute("PRAGMA table_info(consensus_records)")
        _cr_cols = {row[1] for row in cursor.fetchall()}
        for _col, _ddl in (
            ("kind", "VARCHAR(50)"), ("response_due_at", "DATETIME"), ("from_label", "VARCHAR(100)"),
            ("approved_by", "INTEGER"), ("approved_at", "DATETIME"),
            ("confirmed_by", "INTEGER"), ("confirmed_at", "DATETIME"),
        ):
            if _col not in _cr_cols:
                cursor.execute(f"ALTER TABLE consensus_records ADD COLUMN {_col} {_ddl}")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_kind ON consensus_records(kind)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_project_id ON consensus_records(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_task_id ON consensus_records(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_from_user_id ON consensus_records(from_user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_to_user_id ON consensus_records(to_user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_status ON consensus_records(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_records_recorded_by ON consensus_records(recorded_by)")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_consensus_source_client_request ON consensus_records(source, client_request_id)")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS consensus_record_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id INTEGER NOT NULL,
                from_status VARCHAR(20),
                to_status VARCHAR(20) NOT NULL,
                condition_text TEXT,
                note TEXT,
                changed_at DATETIME,
                changed_by INTEGER,
                change_source VARCHAR(50),
                FOREIGN KEY(record_id) REFERENCES consensus_records(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_record_history_record_id ON consensus_record_history(record_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_consensus_record_history_changed_at ON consensus_record_history(changed_at)")

        _migrate_cmd820(cursor)   # cmd_820: 案件の部屋・既読・添付・担当履歴・project_posts.title・decisions の出典列
        _migrate_cmd822(cursor)   # cmd_822: 球の所在・Delivery の版/asset/出荷日(追加のみ)
        conn.commit()
        print("Score 関連テーブルの確認・作成を完了しました。")

        # --- Ryoji 殿のメンバーロールと検証用マイルストーンイベントの自動セットアップ ---
        print("=== Ryoji 殿用テストデータの自動セットアップを開始 ===")
        try:
            # 1. users テーブルに id=99 が存在するか確認し、いなければ作成 (外部キー制約エラー回避)
            cursor.execute("SELECT id FROM users WHERE id=99")
            if not cursor.fetchone():
                print("ユーザー id=99 が存在しないため、テスト用に作成します...")
                cursor.execute("""
                    INSERT INTO users (id, username, email, hashed_password, role, full_name, is_active)
                    VALUES (99, 'ryoji_spec', 'ryoji_spec@example.com', 'dummy_hash', 'admin', 'Ryoji Spec Admin', 1)
                """)
                conn.commit()

            # 2. score_user_roles に id=28 および id=99 を project_id=72 (marukome) のメンバーとして登録
            for uid in [28, 99]:
                cursor.execute("SELECT id FROM score_user_roles WHERE user_id=? AND project_id=?", (uid, 72))
                if not cursor.fetchone():
                    print(f"score_user_roles に user_id={uid} × project_id=72 のメンバー紐付けを登録します...")
                    cursor.execute("""
                        INSERT INTO score_user_roles (user_id, project_id, role)
                        VALUES (?, 72, 'director')
                    """, (uid,))
                    conn.commit()

            # 3. events テーブルにテスト用マイルストーンイベントを追加
            cursor.execute("SELECT id FROM events WHERE title='【テスト】v05 全体納品マイルストーン'")
            if not cursor.fetchone():
                print("events テーブルに検証用の共有マイルストーンイベントを作成します...")
                cursor.execute("""
                    INSERT INTO events (project_id, title, description, start_time, end_time, type, allDay, status, user_ids, participants)
                    VALUES (72, '【テスト】v05 全体納品マイルストーン', '検証用テストデータ', '2026-06-10 00:00:00', '2026-06-10 01:00:00', 'MILESTONE', 1, 'offline', '[]', '[]')
                """)
                conn.commit()
                
            print("=== Ryoji 殿用テストデータの自動セットアップを完了 ===")
        except Exception as data_err:
            print(f"警告: テストデータの自動セットアップ中にエラーが発生しました（無視して続行します）: {data_err}")

        conn.close()
        
    except sqlite3.Error as e:
        print(f"DBマイグレーション中にエラーが発生しました: {e}")

if __name__ == "__main__":
    check_and_migrate_db()
