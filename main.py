import flet as ft
import sqlite3
import threading
import time
import datetime
import json
import os
import sys

# محاولة استيراد مكتبات سطح المكتب للإشعارات وصينية النظام (System Tray)
try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False

try:
    from plyer import notification as sys_notification
    HAS_PLYER = True
except ImportError:
    HAS_PLYER = False


# ==============================================================================
# 1. طبقة قاعدة البيانات (SQLite) لحفظ المهام والمؤقتات محلياً
# ==============================================================================
class DatabaseManager:
    def __init__(self, db_name="smart_reminders_data.db"):
        # تحديد مسار الحفظ بجانب الملف لضمان عدم فقدان البيانات
        # على أندرويد يوفر Flet مجلداً قابلاً للكتابة عبر هذا المتغير
        base_dir = os.getenv("FLET_APP_STORAGE_DATA") or os.path.dirname(os.path.abspath(__file__))
        os.makedirs(base_dir, exist_ok=True)
        self.db_path = os.path.join(base_dir, db_name)
        self.lock = threading.Lock()
        self.init_db()

    def get_connection(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            # جدول المهام والتذكيرات
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    description TEXT,
                    task_type TEXT NOT NULL, -- 'scheduled', 'open', 'timer'
                    due_datetime TEXT,       -- ISO Format YYYY-MM-DD HH:MM:SS
                    timer_duration INTEGER DEFAULT 0, -- بالثواني
                    repeat_mode TEXT DEFAULT 'none',  -- 'none', 'daily', 'weekly', 'monthly'
                    priority TEXT DEFAULT 'medium',   -- 'low', 'medium', 'high'
                    status TEXT DEFAULT 'pending',    -- 'pending', 'completed'
                    notified INTEGER DEFAULT 0,
                    created_at TEXT
                )
            ''')
            # جدول المؤقتات المستقلة
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS timers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    total_seconds INTEGER NOT NULL,
                    remaining_seconds INTEGER NOT NULL,
                    is_running INTEGER DEFAULT 0,
                    last_updated REAL
                )
            ''')
            conn.commit()
            conn.close()

    def add_task(self, title, description, task_type, due_datetime, timer_duration, repeat_mode, priority):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute('''
                INSERT INTO tasks (title, description, task_type, due_datetime, timer_duration, repeat_mode, priority, status, notified, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?)
            ''', (title, description, task_type, due_datetime, timer_duration, repeat_mode, priority, now_str))
            task_id = cursor.lastrowid
            conn.commit()
            conn.close()
            return task_id

    def update_task(self, task_id, title, description, task_type, due_datetime, timer_duration, repeat_mode, priority):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE tasks 
                SET title=?, description=?, task_type=?, due_datetime=?, timer_duration=?, repeat_mode=?, priority=?, notified=0
                WHERE id=?
            ''', (title, description, task_type, due_datetime, timer_duration, repeat_mode, priority, task_id))
            conn.commit()
            conn.close()

    def get_all_tasks(self):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM tasks ORDER BY id DESC')
            rows = [dict(row) for row in cursor.fetchall()]
            conn.close()
            return rows

    def mark_task_completed(self, task_id):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM tasks WHERE id=?', (task_id,))
            task = cursor.fetchone()
            if task:
                task = dict(task)
                # إذا كانت المهمة متكررة، نقوم بجدولة الموعد القادم بدلاً من إغلاقها نهائياً
                if task['repeat_mode'] != 'none' and task['due_datetime']:
                    dt = datetime.datetime.strptime(task['due_datetime'], "%Y-%m-%d %H:%M:%S")
                    if task['repeat_mode'] == 'daily':
                        next_dt = dt + datetime.timedelta(days=1)
                    elif task['repeat_mode'] == 'weekly':
                        next_dt = dt + datetime.timedelta(weeks=1)
                    elif task['repeat_mode'] == 'monthly':
                        next_dt = dt + datetime.timedelta(days=30)
                    cursor.execute('UPDATE tasks SET due_datetime=?, notified=0 WHERE id=?',
                                   (next_dt.strftime("%Y-%m-%d %H:%M:%S"), task_id))
                else:
                    cursor.execute("UPDATE tasks SET status='completed' WHERE id=?", (task_id,))
            conn.commit()
            conn.close()

    def snooze_task(self, task_id, minutes):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            new_dt = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
            cursor.execute('''
                UPDATE tasks SET due_datetime=?, task_type='scheduled', notified=0, status='pending'
                WHERE id=?
            ''', (new_dt.strftime("%Y-%m-%d %H:%M:%S"), task_id))
            conn.commit()
            conn.close()

    def set_notified(self, task_id, state=1):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('UPDATE tasks SET notified=? WHERE id=?', (state, task_id))
            conn.commit()
            conn.close()

    def delete_task(self, task_id):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('DELETE FROM tasks WHERE id=?', (task_id,))
            conn.commit()
            conn.close()

    # --- إدارة المؤقتات المستقلة ---
    def add_timer(self, label, total_seconds):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO timers (label, total_seconds, remaining_seconds, is_running, last_updated)
                VALUES (?, ?, ?, 1, ?)
            ''', (label, total_seconds, total_seconds, time.time()))
            conn.commit()
            conn.close()

    def get_timers(self):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM timers ORDER BY id DESC')
            rows = [dict(row) for row in cursor.fetchall()]
            conn.close()
            return rows

    def update_timer_state(self, timer_id, remaining_seconds, is_running):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE timers SET remaining_seconds=?, is_running=?, last_updated=?
                WHERE id=?
            ''', (remaining_seconds, is_running, time.time(), timer_id))
            conn.commit()
            conn.close()

    def delete_timer(self, timer_id):
        with self.lock:
            conn = self.get_connection()
            cursor = conn.cursor()
            cursor.execute('DELETE FROM timers WHERE id=?', (timer_id,))
            conn.commit()
            conn.close()


# ==============================================================================
# 2. نظام الإشعارات الاحترافي (فقاعات الدردشة + إشعار النظام الأصلي)
# ==============================================================================
class NotificationEngine:
    def __init__(self, page: ft.Page, db: DatabaseManager, on_refresh_ui):
        self.page = page
        self.db = db
        self.on_refresh_ui = on_refresh_ui
        self.active_popups = set()

    def trigger_notification(self, task_id, title, description, time_str, is_timer=False):
        if task_id in self.active_popups:
            return
        self.active_popups.add(task_id)

        # 1. إرسال إشعار حقيقي لنظام التشغيل (Windows / Linux / Android)
        if HAS_PLYER:
            try:
                sys_notification.notify(
                    title=f"🔔 Smart Reminder: {title}",
                    message=f"{description or 'حان موعد المهمة الآن!'}\nالوقت: {time_str}",
                    app_name="Smart Reminder",
                    timeout=10
                )
            except Exception:
                pass

        # إصدار صوت تنبيه النظام
        try:
            if sys.platform == "win32":
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            else:
                print("\a", end="", flush=True)
        except Exception:
            pass

        # 2. إظهار نافذة الإشعار التفاعلية المصممة بأسلوب فقاعات Telegram / WhatsApp
        self.show_chat_style_notification(task_id, title, description, time_str, is_timer)

    def show_chat_style_notification(self, task_id, title, description, time_str, is_timer):
        def close_popup(e=None):
            if task_id in self.active_popups:
                self.active_popups.remove(task_id)
            if popup_container in self.page.overlay:
                self.page.overlay.remove(popup_container)
                self.page.update()

        def handle_complete(e):
            if not is_timer:
                self.db.mark_task_completed(task_id)
            close_popup()
            self.on_refresh_ui()

        def handle_snooze(minutes):
            def _snooze(e):
                if not is_timer:
                    self.db.snooze_task(task_id, minutes)
                else:
                    self.db.add_timer(f"تأجيل: {title}", minutes * 60)
                close_popup()
                self.on_refresh_ui()
            return _snooze

        def handle_open(e):
            # إظهار النافذة الرئيسية إذا كانت مخفية في صينية النظام
            try:
                self.page.window.visible = True
                self.page.window.minimized = False
                self.page.window.to_front()
            except Exception:
                pass  # لا توجد نافذة على الهاتف
            close_popup()
            self.on_refresh_ui()

        # تصميم فقاعة الإشعار بأسلوب رسائل Telegram / WhatsApp الداكنة
        chat_bubble = ft.Container(
            width=370,
            padding=16,
            border_radius=ft.border_radius.only(top_left=20, top_right=20, bottom_left=4, bottom_right=20),
            gradient=ft.LinearGradient(
                begin=ft.alignment.top_left,
                end=ft.alignment.bottom_right,
                colors=["#1E293B", "#0F172A"]
            ),
            border=ft.border.all(1.5, "#6366F1"),
            shadow=ft.BoxShadow(
                spread_radius=2,
                blur_radius=20,
                color=ft.Colors.with_opacity(0.6, "#000000"),
                offset=ft.Offset(0, 8)
            ),
            content=ft.Column(
                spacing=10,
                tight=True,
                controls=[
                    # رأس الرسالة (أيقونة التطبيق + الاسم + زر الإغلاق)
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Row(
                                spacing=8,
                                controls=[
                                    ft.Container(
                                        width=32, height=32, border_radius=16,
                                        gradient=ft.LinearGradient(colors=["#6366F1", "#8B5CF6"]),
                                        content=ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE, color="white", size=18),
                                        alignment=ft.alignment.center
                                    ),
                                    ft.Column(
                                        spacing=0,
                                        controls=[
                                            ft.Text("Smart Reminder", size=13, weight=ft.FontWeight.BOLD, color="#A5B4FC"),
                                            ft.Text("رسالة تذكير جديدة • الآن", size=10, color="#94A3B8")
                                        ]
                                    )
                                ]
                            ),
                            ft.IconButton(ft.Icons.CLOSE, icon_size=16, icon_color="#94A3B8", on_click=close_popup)
                        ]
                    ),
                    # فقاعة المحتوى الداخلية
                    ft.Container(
                        padding=12,
                        border_radius=14,
                        bgcolor="#263349",
                        content=ft.Column(
                            spacing=6,
                            controls=[
                                ft.Text(title, size=15, weight=ft.FontWeight.BOLD, color="#F8FAFC"),
                                ft.Text(
                                    description if description else "لا يوجد وصف إضافي لهذه المهمة.",
                                    size=13, color="#CBD5E1", max_lines=3, overflow=ft.TextOverflow.ELLIPSIS
                                ),
                                ft.Row(
                                    alignment=ft.MainAxisAlignment.END,
                                    spacing=4,
                                    controls=[
                                        ft.Text(time_str, size=11, color="#94A3B8"),
                                        ft.Icon(ft.Icons.DONE_ALL, size=14, color="#38BDF8")
                                    ]
                                )
                            ]
                        )
                    ),
                    # الأزرار التفاعلية الخمسة المطلوبة
                    ft.Row(
                        spacing=6,
                        controls=[
                            ft.ElevatedButton(
                                "تم الإنجاز",
                                icon=ft.Icons.CHECK_CIRCLE,
                                bgcolor="#10B981",
                                color="white",
                                style=ft.ButtonStyle(padding=8, shape=ft.RoundedRectangleBorder(radius=10)),
                                expand=True,
                                on_click=handle_complete
                            ),
                            ft.OutlinedButton(
                                "فتح المهمة",
                                icon=ft.Icons.OPEN_IN_NEW,
                                style=ft.ButtonStyle(
                                    padding=8,
                                    color="#A5B4FC",
                                    side=ft.BorderSide(1, "#6366F1"),
                                    shape=ft.RoundedRectangleBorder(radius=10)
                                ),
                                on_click=handle_open
                            )
                        ]
                    ),
                    ft.Row(
                        spacing=5,
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.TextButton("تأجيل 5 د", on_click=handle_snooze(5), style=ft.ButtonStyle(color="#38BDF8", padding=4)),
                            ft.TextButton("تأجيل 15 د", on_click=handle_snooze(15), style=ft.ButtonStyle(color="#38BDF8", padding=4)),
                            ft.TextButton("تأجيل ساعة", on_click=handle_snooze(60), style=ft.ButtonStyle(color="#38BDF8", padding=4)),
                        ]
                    )
                ]
            )
        )

        popup_container = ft.Container(
            right=20,
            bottom=20,
            content=chat_bubble,
            animate_opacity=300,
            animate_position=300
        )

        self.page.overlay.append(popup_container)
        self.page.update()


# ==============================================================================
# 3. التطبيق الرئيسي وواجهة المستخدم (UI/UX)
# ==============================================================================
class SmartReminderApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.is_mobile = page.platform in (ft.PagePlatform.ANDROID, ft.PagePlatform.IOS)
        self.db = DatabaseManager()
        self.setup_page()

        self.current_nav = "dashboard"
        self.search_query = ""
        self.filter_priority = "all"
        self.filter_date = ""

        # تهيئة محرك الإشعارات
        self.notifier = NotificationEngine(self.page, self.db, self.refresh_ui)

        # عناصر الواجهة الديناميكية
        self.clock_text = ft.Text("", size=22, weight=ft.FontWeight.BOLD, color="#F8FAFC")
        self.date_text = ft.Text("", size=13, color="#94A3B8")
        self.next_reminder_text = ft.Text("لا توجد تذكيرات قادمة", size=14, weight=ft.FontWeight.W_600, color="#E2E8F0")
        self.next_countdown_text = ft.Text("--:--:--", size=20, weight=ft.FontWeight.BOLD, color="#818CF8")

        self.stat_today = ft.Text("0", size=26, weight=ft.FontWeight.BOLD, color="#F8FAFC")
        self.stat_completed = ft.Text("0", size=26, weight=ft.FontWeight.BOLD, color="#34D399")
        self.stat_pending = ft.Text("0", size=26, weight=ft.FontWeight.BOLD, color="#FBBF24")

        self.main_content_area = ft.Column(expand=True, scroll=ft.ScrollMode.AUTO, spacing=16)

        # بناء الهيكل العام
        self.build_layout()

        # إعداد صينية النظام (System Tray) للعمل في الخلفية
        self.setup_system_tray()

        # تشغيل حلقة المراقبة في الخلفية (تحديث الساعة + فحص التذكيرات + المؤقتات)
        self.running = True
        self.bg_thread = threading.Thread(target=self.background_worker, daemon=True)
        self.bg_thread.start()

        # تحديث أولي للبيانات
        self.refresh_ui()

    def setup_page(self):
        self.page.title = "Smart Reminder Pro — إدارة المهام والتذكيرات"
        self.page.theme_mode = ft.ThemeMode.DARK
        self.page.rtl = True  # دعم كامل للغة العربية من اليمين إلى اليسار
        self.page.bgcolor = "#0B0F19"
        self.page.padding = 0
        if not self.is_mobile:
            self.page.window.width = 1150
            self.page.window.height = 760
            self.page.window.min_width = 380
            self.page.window.min_height = 600

            # منع إغلاق التطبيق نهائياً عند الضغط على X وإخفاؤه في الخلفية (System Tray)
            self.page.window.prevent_close = True
            self.page.window.on_event = self.on_window_event

        self.page.theme = ft.Theme(
            color_scheme_seed="#6366F1",
            font_family=None if self.is_mobile else "Segoe UI"
        )

    def on_window_event(self, e):
        if e.data == "close":
            if HAS_TRAY and sys.platform in ("win32", "linux", "darwin"):
                self.page.window.visible = False
                self.page.update()
                if HAS_PLYER:
                    try:
                        sys_notification.notify(
                            title="Smart Reminder يعمل في الخلفية",
                            message="ستصلك جميع التذكيرات في موعدها المحدد.",
                            timeout=4
                        )
                    except Exception:
                        pass
            else:
                self.running = False
                self.page.window.destroy()

    def setup_system_tray(self):
        if self.is_mobile or not HAS_TRAY or sys.platform not in ("win32", "linux", "darwin"):
            return

        def create_icon_image():
            img = Image.new('RGB', (64, 64), color=(99, 102, 241))
            d = ImageDraw.Draw(img)
            d.ellipse((14, 14, 50, 50), fill=(255, 255, 255))
            d.ellipse((24, 24, 40, 40), fill=(99, 102, 241))
            return img

        def on_show(icon, item):
            self.page.window.visible = True
            self.page.window.minimized = False
            self.page.window.to_front()
            self.page.update()

        def on_quit(icon, item):
            self.running = False
            icon.stop()
            self.page.window.prevent_close = False
            self.page.window.destroy()

        menu = pystray.Menu(
            pystray.MenuItem("فتح Smart Reminder", on_show, default=True),
            pystray.MenuItem("إغلاق البرنامج نهائياً", on_quit)
        )
        self.tray_icon = pystray.Icon("SmartReminder", create_icon_image(), "Smart Reminder Pro", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    # --------------------------------------------------------------------------
    # بناء الهيكل العام والقائمة الجانبية
    # --------------------------------------------------------------------------
    def build_layout(self):
        nav_items = [
            ("dashboard", "الرئيسية (Dashboard)", ft.Icons.DASHBOARD_ROUNDED),
            ("all", "جميع المهام", ft.Icons.LIST_ALT_ROUNDED),
            ("today", "مهام اليوم", ft.Icons.TODAY_ROUNDED),
            ("upcoming", "المهام القادمة", ft.Icons.UPCOMING_ROUNDED),
            ("overdue", "المهام المتأخرة", ft.Icons.WARNING_AMBER_ROUNDED),
            ("completed", "المهام المكتملة", ft.Icons.TASK_ALT_ROUNDED),
            ("open", "بدون موعد محدد", ft.Icons.ALL_INCLUSIVE_ROUNDED),
            ("timers", "المؤقتات المتعددة", ft.Icons.TIMER_ROUNDED),
        ]

        self.nav_controls = []
        for key, label, icon in nav_items:
            btn = ft.Container(
                data=key,
                padding=ft.padding.symmetric(horizontal=14, vertical=12),
                border_radius=12,
                on_click=lambda e, k=key: self.switch_nav(k),
                content=ft.Row(
                    spacing=12,
                    controls=[
                        ft.Icon(icon, size=20, color="#94A3B8"),
                        ft.Text(label, size=14, weight=ft.FontWeight.W_500, color="#CBD5E1")
                    ]
                )
            )
            self.nav_controls.append(btn)

        sidebar = ft.Container(
            width=250,
            bgcolor="#111827",
            padding=16,
            border=ft.border.only(left=ft.BorderSide(1, "#1F2937")),
            content=ft.Column(
                spacing=8,
                controls=[
                    # شعار التطبيق
                    ft.Container(
                        padding=ft.padding.only(bottom=16, top=6),
                        content=ft.Row(
                            spacing=10,
                            controls=[
                                ft.Container(
                                    width=40, height=40, border_radius=12,
                                    gradient=ft.LinearGradient(colors=["#6366F1", "#8B5CF6"]),
                                    content=ft.Icon(ft.Icons.ALARM_ON_ROUNDED, color="white", size=24),
                                    alignment=ft.alignment.center
                                ),
                                ft.Column(
                                    spacing=0,
                                    controls=[
                                        ft.Text("Smart Reminder", size=16, weight=ft.FontWeight.BOLD, color="white"),
                                        ft.Text("إدارة الوقت بذكاء", size=11, color="#818CF8")
                                    ]
                                )
                            ]
                        )
                    ),
                    ft.ElevatedButton(
                        "إضافة تذكير جديد",
                        icon=ft.Icons.ADD_ROUNDED,
                        height=45,
                        width=220,
                        style=ft.ButtonStyle(
                            bgcolor={"": "#6366F1", "hovered": "#4F46E5"},
                            color="white",
                            shape=ft.RoundedRectangleBorder(radius=12)
                        ),
                        on_click=lambda e: self.open_task_dialog()
                    ),
                    ft.Divider(height=16, color="#1F2937"),
                    ft.Column(controls=self.nav_controls, spacing=4, expand=True, scroll=ft.ScrollMode.AUTO),
                ]
            )
        )

        # شريط البحث والتصفية العلوي
        self.search_field = ft.TextField(
            hint_text="ابحث عن مهمة أو وصف...",
            prefix_icon=ft.Icons.SEARCH,
            height=42,
            text_size=13,
            border_radius=12,
            bgcolor="#111827",
            border_color="#1F2937",
            expand=True,
            on_change=self.on_filter_change
        )

        self.priority_filter_dd = ft.Dropdown(
            width=150,
            text_size=13,
            value="all",
            border_radius=12,
            bgcolor="#111827",
            border_color="#1F2937",
            options=[
                ft.dropdown.Option("all", "كل الأولويات"),
                ft.dropdown.Option("high", "أولوية عالية"),
                ft.dropdown.Option("medium", "أولوية متوسطة"),
                ft.dropdown.Option("low", "أولوية منخفضة"),
            ],
            on_change=self.on_filter_change
        )

        self.date_filter_field = ft.TextField(
            hint_text="تاريخ (YYYY-MM-DD)",
            width=165,
            height=42,
            text_size=13,
            border_radius=12,
            bgcolor="#111827",
            border_color="#1F2937",
            on_change=self.on_filter_change
        )

        clear_btn = ft.IconButton(
            ft.Icons.FILTER_ALT_OFF_ROUNDED,
            tooltip="مسح التصفية",
            icon_color="#94A3B8",
            on_click=self.clear_filters
        )

        if self.is_mobile:
            # على الهاتف: صف البحث ثم صف التصفية، وشريط تنقل أفقي
            self.priority_filter_dd.width = None
            self.priority_filter_dd.expand = True
            self.date_filter_field.width = None
            self.date_filter_field.expand = True
            self.date_filter_field.hint_text = "YYYY-MM-DD"
            top_bar = ft.Container(
                padding=ft.padding.symmetric(horizontal=12, vertical=10),
                bgcolor="#0F1523",
                border=ft.border.only(bottom=ft.BorderSide(1, "#1F2937")),
                content=ft.Column(
                    spacing=8,
                    controls=[
                        ft.Row(spacing=8, controls=[self.search_field, clear_btn]),
                        ft.Row(spacing=8, controls=[self.priority_filter_dd, self.date_filter_field]),
                        ft.Row(controls=self.nav_controls, scroll=ft.ScrollMode.AUTO, spacing=6),
                    ]
                )
            )
        else:
            top_bar = ft.Container(
                padding=ft.padding.symmetric(horizontal=24, vertical=14),
                bgcolor="#0F1523",
                border=ft.border.only(bottom=ft.BorderSide(1, "#1F2937")),
                content=ft.Row(
                    spacing=12,
                    controls=[
                        self.search_field,
                        self.priority_filter_dd,
                        self.date_filter_field,
                        clear_btn
                    ]
                )
            )

        main_area = ft.Column(
            expand=True,
            spacing=0,
            controls=[
                top_bar,
                ft.Container(
                    expand=True,
                    padding=12 if self.is_mobile else 24,
                    content=self.main_content_area
                )
            ]
        )

        if self.is_mobile:
            # زر عائم لإضافة تذكير + منطقة آمنة (لا تتداخل مع شريط الحالة)
            self.page.floating_action_button = ft.FloatingActionButton(
                icon=ft.Icons.ADD_ROUNDED,
                bgcolor="#6366F1",
                on_click=lambda e: self.open_task_dialog()
            )
            self.page.add(ft.SafeArea(content=main_area, expand=True))
        else:
            self.page.add(
                ft.Row(
                    expand=True,
                    spacing=0,
                    controls=[sidebar, main_area]
                )
            )
        self.update_nav_styles()

    def switch_nav(self, nav_key):
        self.current_nav = nav_key
        self.update_nav_styles()
        self.refresh_ui()

    def update_nav_styles(self):
        for btn in self.nav_controls:
            is_selected = (btn.data == self.current_nav)
            btn.bgcolor = "#1E293B" if is_selected else None
            btn.border = ft.border.all(1, "#6366F1") if is_selected else None
            btn.content.controls[0].color = "#818CF8" if is_selected else "#94A3B8"
            btn.content.controls[1].color = "white" if is_selected else "#CBD5E1"

    def on_filter_change(self, e):
        self.search_query = self.search_field.value.strip().lower()
        self.filter_priority = self.priority_filter_dd.value
        self.filter_date = self.date_filter_field.value.strip()
        self.refresh_ui()

    def clear_filters(self, e):
        self.search_field.value = ""
        self.priority_filter_dd.value = "all"
        self.date_filter_field.value = ""
        self.search_query = ""
        self.filter_priority = "all"
        self.filter_date = ""
        self.refresh_ui()

    # --------------------------------------------------------------------------
    # بناء الصفحة الرئيسية (Dashboard) وقوائم المهام
    # --------------------------------------------------------------------------
    def refresh_ui(self):
        tasks = self.db.get_all_tasks()
        now = datetime.datetime.now()
        today_str = now.strftime("%Y-%m-%d")

        # تصنيف المهام
        today_tasks = []
        upcoming_tasks = []
        overdue_tasks = []
        completed_tasks = []
        open_tasks = []

        for t in tasks:
            if t['status'] == 'completed':
                completed_tasks.append(t)
                continue

            if t['task_type'] == 'open' or not t['due_datetime']:
                open_tasks.append(t)
                continue

            due_dt = datetime.datetime.strptime(t['due_datetime'], "%Y-%m-%d %H:%M:%S")
            if due_dt.strftime("%Y-%m-%d") == today_str:
                today_tasks.append(t)

            if due_dt < now:
                overdue_tasks.append(t)
            else:
                upcoming_tasks.append(t)

        # تحديث إحصائيات Dashboard
        self.stat_today.value = str(len(today_tasks))
        self.stat_completed.value = str(len(completed_tasks))
        self.stat_pending.value = str(len(tasks) - len(completed_tasks))

        # إيجاد أقرب تذكير قادم
        upcoming_sorted = sorted(
            upcoming_tasks,
            key=lambda x: datetime.datetime.strptime(x['due_datetime'], "%Y-%m-%d %H:%M:%S")
        )
        if upcoming_sorted:
            nearest = upcoming_sorted[0]
            self.next_reminder_text.value = f"{nearest['title']} ({nearest['due_datetime'][11:16]})"
        else:
            self.next_reminder_text.value = "لا توجد تذكيرات قادمة مجدولة"
            self.next_countdown_text.value = "--:--:--"

        self.main_content_area.controls.clear()

        if self.current_nav == "dashboard":
            self.render_dashboard(today_tasks)
        elif self.current_nav == "timers":
            self.render_timers_view()
        else:
            mapping = {
                "all": ("جميع المهام", tasks),
                "today": ("مهام اليوم", today_tasks),
                "upcoming": ("المهام القادمة", upcoming_tasks),
                "overdue": ("المهام المتأخرة", overdue_tasks),
                "completed": ("المهام المكتملة", completed_tasks),
                "open": ("المهام بدون موعد محدد", open_tasks),
            }
            section_title, target_list = mapping.get(self.current_nav, ("المهام", tasks))
            filtered = self.apply_search_filters(target_list)
            self.render_task_section(section_title, filtered)

        self.page.update()

    def apply_search_filters(self, task_list):
        result = []
        for t in task_list:
            if self.search_query:
                in_title = self.search_query in t['title'].lower()
                in_desc = self.search_query in (t['description'] or "").lower()
                if not (in_title or in_desc):
                    continue
            if self.filter_priority != "all" and t['priority'] != self.filter_priority:
                continue
            if self.filter_date:
                if not t['due_datetime'] or not t['due_datetime'].startswith(self.filter_date):
                    continue
            result.append(t)
        return result

    def render_dashboard(self, today_tasks):
        # بطاقة الترحيب والساعة والعد التنازلي لأقرب مهمة
        hero_card = ft.Container(
            padding=24,
            border_radius=20,
            gradient=ft.LinearGradient(
                begin=ft.alignment.top_right,
                end=ft.alignment.bottom_left,
                colors=["#312E81", "#1E1B4B", "#111827"]
            ),
            border=ft.border.all(1, "#4338CA"),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                wrap=True,
                controls=[
                    ft.Column(
                        spacing=6,
                        controls=[
                            ft.Text("أهلاً بك مجدداً 👋", size=24, weight=ft.FontWeight.BOLD, color="white"),
                            ft.Text("نظم يومك ومهامك الدراسية والشخصية بدقة عالية.", size=14, color="#C7D2FE"),
                            ft.Container(height=6),
                            ft.Row(
                                spacing=16,
                                controls=[
                                    ft.Row([ft.Icon(ft.Icons.ACCESS_TIME, color="#818CF8", size=20), self.clock_text]),
                                    ft.Row([ft.Icon(ft.Icons.CALENDAR_MONTH, color="#818CF8", size=18), self.date_text]),
                                ]
                            )
                        ]
                    ),
                    ft.Container(
                        padding=18,
                        border_radius=16,
                        bgcolor=ft.Colors.with_opacity(0.45, "#0F172A"),
                        border=ft.border.all(1, "#6366F1"),
                        content=ft.Column(
                            spacing=4,
                            horizontal_alignment=ft.CrossAxisAlignment.END,
                            controls=[
                                ft.Text("أقرب تذكير قادم", size=12, color="#A5B4FC"),
                                self.next_reminder_text,
                                self.next_countdown_text,
                            ]
                        )
                    )
                ]
            )
        )

        # بطاقات الإحصائيات
        def stat_box(title, value_control, icon, accent_color):
            return ft.Container(
                expand=True,
                padding=20,
                border_radius=16,
                bgcolor="#111827",
                border=ft.border.all(1, "#1F2937"),
                content=ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Column(
                            spacing=4,
                            controls=[
                                ft.Text(title, size=13, color="#94A3B8"),
                                value_control
                            ]
                        ),
                        ft.Container(
                            width=46, height=46, border_radius=14,
                            bgcolor=ft.Colors.with_opacity(0.15, accent_color),
                            content=ft.Icon(icon, color=accent_color, size=24),
                            alignment=ft.alignment.center
                        )
                    ]
                )
            )

        stats_row = ft.Row(
            spacing=16,
            controls=[
                stat_box("مهام اليوم", self.stat_today, ft.Icons.TODAY_ROUNDED, "#6366F1"),
                stat_box("المهام المكتملة", self.stat_completed, ft.Icons.CHECK_CIRCLE_ROUNDED, "#10B981"),
                stat_box("المهام المتبقية", self.stat_pending, ft.Icons.PENDING_ACTIONS_ROUNDED, "#F59E0B"),
            ]
        )

        self.main_content_area.controls.append(hero_card)
        self.main_content_area.controls.append(stats_row)

        # قائمة مهام اليوم في الرئيسية
        filtered_today = self.apply_search_filters(today_tasks)
        self.render_task_section("قائمة مهام اليوم", filtered_today)

    def render_task_section(self, title, tasks):
        header = ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            controls=[
                ft.Text(f"{title} ({len(tasks)})", size=18, weight=ft.FontWeight.BOLD, color="#F8FAFC"),
                ft.ElevatedButton(
                    "مهمة جديدة",
                    icon=ft.Icons.ADD,
                    style=ft.ButtonStyle(bgcolor="#1E293B", color="#A5B4FC"),
                    on_click=lambda e: self.open_task_dialog()
                )
            ]
        )
        self.main_content_area.controls.append(header)

        if not tasks:
            empty_box = ft.Container(
                padding=40,
                border_radius=16,
                bgcolor="#111827",
                border=ft.border.all(1, "#1F2937"),
                alignment=ft.alignment.center,
                content=ft.Column(
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    spacing=8,
                    controls=[
                        ft.Icon(ft.Icons.INBOX_ROUNDED, size=48, color="#475569"),
                        ft.Text("لا توجد مهام في هذا القسم حالياً", size=15, color="#94A3B8")
                    ]
                )
            )
            self.main_content_area.controls.append(empty_box)
            return

        for t in tasks:
            self.main_content_area.controls.append(self.build_task_card(t))

    def build_task_card(self, task):
        priority_map = {
            "high": ("عالية", "#EF4444"),
            "medium": ("متوسطة", "#F59E0B"),
            "low": ("منخفضة", "#10B981")
        }
        p_label, p_color = priority_map.get(task['priority'], ("متوسطة", "#F59E0B"))

        repeat_map = {
            "none": "",
            "daily": "• تكرار يومي",
            "weekly": "• تكرار أسبوعي",
            "monthly": "• تكرار شهري"
        }
        rep_text = repeat_map.get(task['repeat_mode'], "")

        is_done = (task['status'] == 'completed')
        due_display = task['due_datetime'] if task['due_datetime'] else "مهمة مفتوحة (بدون موعد)"

        return ft.Container(
            padding=16,
            border_radius=16,
            bgcolor="#111827" if not is_done else "#0D131F",
            border=ft.border.all(1, "#1F2937"),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.Row(
                        spacing=14,
                        expand=True,
                        controls=[
                            ft.Checkbox(
                                value=is_done,
                                fill_color="#10B981",
                                on_change=lambda e, tid=task['id']: self.toggle_task_done(tid)
                            ),
                            ft.Column(
                                spacing=4,
                                expand=True,
                                controls=[
                                    ft.Row(
                                        spacing=8,
                                        controls=[
                                            ft.Text(
                                                task['title'],
                                                size=16,
                                                weight=ft.FontWeight.BOLD,
                                                color="#64748B" if is_done else "#F8FAFC",
                                                style=ft.TextStyle(
                                                    decoration=ft.TextDecoration.LINE_THROUGH if is_done else None
                                                )
                                            ),
                                            ft.Container(
                                                padding=ft.padding.symmetric(horizontal=8, vertical=2),
                                                border_radius=8,
                                                bgcolor=ft.Colors.with_opacity(0.15, p_color),
                                                content=ft.Text(p_label, size=11, color=p_color, weight=ft.FontWeight.BOLD)
                                            )
                                        ]
                                    ),
                                    ft.Text(
                                        task['description'] or "بدون وصف",
                                        size=13,
                                        color="#94A3B8",
                                        max_lines=2,
                                        overflow=ft.TextOverflow.ELLIPSIS
                                    ),
                                    ft.Row(
                                        spacing=8,
                                        controls=[
                                            ft.Icon(ft.Icons.SCHEDULE, size=14, color="#818CF8"),
                                            ft.Text(f"{due_display} {rep_text}", size=12, color="#818CF8")
                                        ]
                                    )
                                ]
                            )
                        ]
                    ),
                    ft.Row(
                        spacing=4,
                        controls=[
                            ft.IconButton(
                                ft.Icons.NOTIFICATIONS_ACTIVE_OUTLINED,
                                tooltip="معاينة الإشعار الآن",
                                icon_color="#38BDF8",
                                on_click=lambda e, tk=task: self.notifier.trigger_notification(
                                    tk['id'], tk['title'], tk['description'],
                                    tk['due_datetime'][11:16] if tk['due_datetime'] else "الآن"
                                )
                            ),
                            ft.IconButton(
                                ft.Icons.EDIT_OUTLINED,
                                tooltip="تعديل المهمة",
                                icon_color="#A5B4FC",
                                on_click=lambda e, tk=task: self.open_task_dialog(tk)
                            ),
                            ft.IconButton(
                                ft.Icons.DELETE_OUTLINE_ROUNDED,
                                tooltip="حذف المهمة",
                                icon_color="#F87171",
                                on_click=lambda e, tid=task['id']: self.delete_task_action(tid)
                            )
                        ]
                    )
                ]
            )
        )

    def toggle_task_done(self, task_id):
        self.db.mark_task_completed(task_id)
        self.refresh_ui()

    def delete_task_action(self, task_id):
        self.db.delete_task(task_id)
        self.refresh_ui()

    # --------------------------------------------------------------------------
    # نافذة إضافة وتعديل التذكيرات
    # --------------------------------------------------------------------------
    def open_task_dialog(self, edit_task=None):
        now = datetime.datetime.now()
        default_date = now.strftime("%Y-%m-%d")
        default_hour = f"{now.hour:02d}"
        default_min = f"{(now.minute + 5) % 60:02d}"

        if edit_task and edit_task['due_datetime']:
            default_date = edit_task['due_datetime'][:10]
            default_hour = edit_task['due_datetime'][11:13]
            default_min = edit_task['due_datetime'][14:16]

        title_input = ft.TextField(
            label="عنوان التذكير *",
            value=edit_task['title'] if edit_task else "",
            border_radius=12
        )
        desc_input = ft.TextField(
            label="وصف تفصيلي (اختياري)",
            value=edit_task['description'] if edit_task else "",
            multiline=True,
            min_lines=2,
            border_radius=12
        )

        type_dd = ft.Dropdown(
            label="نوع التذكير",
            value=edit_task['task_type'] if edit_task else "scheduled",
            border_radius=12,
            options=[
                ft.dropdown.Option("scheduled", "تذكير بوقت محدد"),
                ft.dropdown.Option("timer", "تذكير بمؤقت تنازلي (Countdown)"),
                ft.dropdown.Option("open", "مهمة مفتوحة (بدون موعد)"),
            ]
        )

        # حقول الوقت والتاريخ
        date_input = ft.TextField(label="التاريخ (YYYY-MM-DD)", value=default_date, width=160, border_radius=12)
        hour_input = ft.TextField(label="الساعة (00-23)", value=default_hour, width=105, border_radius=12)
        min_input = ft.TextField(label="الدقيقة (00-59)", value=default_min, width=105, border_radius=12)

        # حقول المؤقت التنازلي
        t_hours = ft.TextField(label="ساعات", value="0", width=110, border_radius=12)
        t_mins = ft.TextField(label="دقائق", value="15", width=110, border_radius=12)
        t_secs = ft.TextField(label="ثواني", value="0", width=110, border_radius=12)

        schedule_row = ft.Row([date_input, hour_input, min_input], visible=(type_dd.value == "scheduled"))
        timer_row = ft.Row([t_hours, t_mins, t_secs], visible=(type_dd.value == "timer"))

        def on_type_change(e):
            schedule_row.visible = (type_dd.value == "scheduled")
            timer_row.visible = (type_dd.value == "timer")
            dialog.update()

        type_dd.on_change = on_type_change

        repeat_dd = ft.Dropdown(
            label="التكرار",
            value=edit_task['repeat_mode'] if edit_task else "none",
            width=185,
            border_radius=12,
            options=[
                ft.dropdown.Option("none", "بدون تكرار"),
                ft.dropdown.Option("daily", "يومياً"),
                ft.dropdown.Option("weekly", "أسبوعياً"),
                ft.dropdown.Option("monthly", "شهرياً"),
            ]
        )

        priority_dd = ft.Dropdown(
            label="الأولوية",
            value=edit_task['priority'] if edit_task else "medium",
            width=185,
            border_radius=12,
            options=[
                ft.dropdown.Option("low", "منخفضة"),
                ft.dropdown.Option("medium", "متوسطة"),
                ft.dropdown.Option("high", "عالية"),
            ]
        )

        error_label = ft.Text("", color="#F87171", size=12)

        def save_task(e):
            title = title_input.value.strip()
            if not title:
                error_label.value = "يرجى إدخال عنوان التذكير أولاً."
                dialog.update()
                return

            t_type = type_dd.value
            due_str = None
            duration_sec = 0

            try:
                if t_type == "scheduled":
                    dt_str = f"{date_input.value.strip()} {int(hour_input.value):02d}:{int(min_input.value):02d}:00"
                    datetime.datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
                    due_str = dt_str
                elif t_type == "timer":
                    h = int(t_hours.value or 0)
                    m = int(t_mins.value or 0)
                    s = int(t_secs.value or 0)
                    duration_sec = h * 3600 + m * 60 + s
                    if duration_sec <= 0:
                        error_label.value = "يجب أن تكون مدة المؤقت أكبر من 0 ثانية."
                        dialog.update()
                        return
                    target_dt = datetime.datetime.now() + datetime.timedelta(seconds=duration_sec)
                    due_str = target_dt.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                error_label.value = "صيغة التاريخ أو الوقت غير صحيحة! مثال: 2026-11-26"
                dialog.update()
                return

            if edit_task:
                self.db.update_task(
                    edit_task['id'], title, desc_input.value.strip(),
                    t_type, due_str, duration_sec, repeat_dd.value, priority_dd.value
                )
            else:
                self.db.add_task(
                    title, desc_input.value.strip(),
                    t_type, due_str, duration_sec, repeat_dd.value, priority_dd.value
                )

            self.page.close(dialog)
            self.refresh_ui()

        dialog = ft.AlertDialog(
            modal=True,
            bgcolor="#111827",
            title=ft.Text("تعديل التذكير" if edit_task else "إضافة تذكير جديد", weight=ft.FontWeight.BOLD),
            content=ft.Container(
                width=420,
                content=ft.Column(
                    tight=True,
                    spacing=12,
                    controls=[
                        title_input,
                        desc_input,
                        type_dd,
                        schedule_row,
                        timer_row,
                        ft.Row([repeat_dd, priority_dd], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                        error_label
                    ]
                )
            ),
            actions=[
                ft.TextButton("إلغاء", on_click=lambda e: self.page.close(dialog)),
                ft.ElevatedButton(
                    "حفظ التذكير",
                    bgcolor="#6366F1",
                    color="white",
                    on_click=save_task
                )
            ]
        )
        self.page.open(dialog)

    # --------------------------------------------------------------------------
    # قسم المؤقتات المتعددة المستقلة (Multi-Timer System)
    # --------------------------------------------------------------------------
    def render_timers_view(self):
        label_in = ft.TextField(label="اسم المؤقت (مثلاً: جلسة دراسة)", width=220, border_radius=12)
        h_in = ft.TextField(label="ساعات", value="0", width=85, border_radius=12)
        m_in = ft.TextField(label="دقائق", value="25", width=85, border_radius=12)
        s_in = ft.TextField(label="ثواني", value="0", width=85, border_radius=12)

        def create_timer(e):
            try:
                total = int(h_in.value or 0) * 3600 + int(m_in.value or 0) * 60 + int(s_in.value or 0)
                if total <= 0:
                    return
                lbl = label_in.value.strip() or "مؤقت سريع"
                self.db.add_timer(lbl, total)
                label_in.value = ""
                self.refresh_ui()
            except ValueError:
                pass

        add_bar = ft.Container(
            padding=18,
            border_radius=16,
            bgcolor="#111827",
            border=ft.border.all(1, "#1F2937"),
            content=ft.Row(
                wrap=True,
                spacing=10,
                controls=[
                    label_in, h_in, m_in, s_in,
                    ft.ElevatedButton(
                        "بدء مؤقت جديد",
                        icon=ft.Icons.PLAY_ARROW_ROUNDED,
                        height=48,
                        style=ft.ButtonStyle(bgcolor="#6366F1", color="white", shape=ft.RoundedRectangleBorder(radius=12)),
                        on_click=create_timer
                    )
                ]
            )
        )

        self.main_content_area.controls.append(
            ft.Text("المؤقتات التنازلية المستقلة", size=20, weight=ft.FontWeight.BOLD, color="white")
        )
        self.main_content_area.controls.append(add_bar)

        timers = self.db.get_timers()
        self.timer_texts = {}

        for tm in timers:
            rem = int(tm['remaining_seconds'])
            hrs, rem_s = divmod(rem, 3600)
            mins, secs = divmod(rem_s, 60)
            time_label = ft.Text(f"{hrs:02d}:{mins:02d}:{secs:02d}", size=32, weight=ft.FontWeight.BOLD, color="#818CF8")
            self.timer_texts[tm['id']] = time_label

            def toggle_tm(e, t_obj=tm):
                new_state = 0 if t_obj['is_running'] else 1
                self.db.update_timer_state(t_obj['id'], t_obj['remaining_seconds'], new_state)
                self.refresh_ui()

            def reset_tm(e, t_obj=tm):
                self.db.update_timer_state(t_obj['id'], t_obj['total_seconds'], 0)
                self.refresh_ui()

            def del_tm(e, tid=tm['id']):
                self.db.delete_timer(tid)
                self.refresh_ui()

            card = ft.Container(
                padding=20,
                border_radius=16,
                bgcolor="#111827",
                border=ft.border.all(1, "#6366F1" if tm['is_running'] else "#1F2937"),
                content=ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[
                        ft.Column(
                            spacing=4,
                            controls=[
                                ft.Text(tm['label'], size=16, weight=ft.FontWeight.BOLD, color="white"),
                                ft.Text("يعمل الآن..." if tm['is_running'] else "متوقف مؤقتاً", size=12, color="#94A3B8")
                            ]
                        ),
                        time_label,
                        ft.Row(
                            spacing=8,
                            controls=[
                                ft.IconButton(
                                    ft.Icons.PAUSE_CIRCLE_FILLED if tm['is_running'] else ft.Icons.PLAY_CIRCLE_FILL,
                                    icon_size=32,
                                    icon_color="#10B981" if not tm['is_running'] else "#F59E0B",
                                    tooltip="تشغيل / إيقاف مؤقت",
                                    on_click=toggle_tm
                                ),
                                ft.IconButton(
                                    ft.Icons.REFRESH_ROUNDED,
                                    icon_size=26,
                                    icon_color="#38BDF8",
                                    tooltip="إعادة ضبط",
                                    on_click=reset_tm
                                ),
                                ft.IconButton(
                                    ft.Icons.DELETE_OUTLINE,
                                    icon_size=26,
                                    icon_color="#F87171",
                                    tooltip="حذف المؤقت",
                                    on_click=del_tm
                                )
                            ]
                        )
                    ]
                )
            )
            self.main_content_area.controls.append(card)

    # --------------------------------------------------------------------------
    # محرك الخلفية (فحص المهام + تحديث المؤقتات + الساعة الحية)
    # --------------------------------------------------------------------------
    def background_worker(self):
        days_ar = ["الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
        while self.running:
            now = datetime.datetime.now()
            self.clock_text.value = now.strftime("%I:%M:%S %p")
            day_name = days_ar[now.weekday()]
            self.date_text.value = f"{day_name}، {now.strftime('%Y-%m-%d')}"

            # 1. فحص المهام المجدولة والمؤقتة
            tasks = self.db.get_all_tasks()
            nearest_diff = None

            for t in tasks:
                if t['status'] == 'completed' or not t['due_datetime']:
                    continue

                due_dt = datetime.datetime.strptime(t['due_datetime'], "%Y-%m-%d %H:%M:%S")
                diff_seconds = (due_dt - now).total_seconds()

                # حساب العد التنازلي لأقرب مهمة قادمة
                if diff_seconds > 0:
                    if nearest_diff is None or diff_seconds < nearest_diff:
                        nearest_diff = diff_seconds

                # إطلاق الإشعار عند حلول الوقت (أو إذا فات الموعد والجهاز كان مغلقاً)
                if diff_seconds <= 0 and t['notified'] == 0:
                    self.db.set_notified(t['id'], 1)
                    self.notifier.trigger_notification(
                        t['id'], t['title'], t['description'], due_dt.strftime("%I:%M %p")
                    )

            if nearest_diff is not None:
                rem = int(nearest_diff)
                h, r = divmod(rem, 3600)
                m, s = divmod(r, 60)
                self.next_countdown_text.value = f"{h:02d}:{m:02d}:{s:02d}"

            # 2. تحديث المؤقتات المستقلة
            timers = self.db.get_timers()
            for tm in timers:
                if tm['is_running'] == 1:
                    elapsed = time.time() - tm['last_updated']
                    new_rem = max(0, tm['remaining_seconds'] - elapsed)
                    if new_rem <= 0:
                        self.db.update_timer_state(tm['id'], 0, 0)
                        self.notifier.trigger_notification(
                            f"tm_{tm['id']}",
                            f"انتهى المؤقت: {tm['label']}",
                            "اكتمل الوقت المحدد للمؤقت التنازلي.",
                            now.strftime("%I:%M %p"),
                            is_timer=True
                        )
                        self.refresh_ui()
                    else:
                        self.db.update_timer_state(tm['id'], new_rem, 1)
                        if self.current_nav == "timers" and hasattr(self, "timer_texts") and tm['id'] in self.timer_texts:
                            rem_i = int(new_rem)
                            h, r = divmod(rem_i, 3600)
                            m, s = divmod(r, 60)
                            self.timer_texts[tm['id']].value = f"{h:02d}:{m:02d}:{s:02d}"

            try:
                self.page.update()
            except Exception:
                pass

            time.sleep(1)


def main(page: ft.Page):
    SmartReminderApp(page)


if __name__ == "__main__":
    if hasattr(ft, "run"):
        ft.run(main)
    else:
        ft.app(target=main)