"""Starter agents created on first launch (4 topics × video + articles)."""

TOPICS = [
    {
        "name": "الاقتصاد",
        "description": "الاقتصاد الكلي والعالمي، الأسواق، السياسات النقدية والمالية، والاتجاهات الاقتصادية وأثرها على الأعمال والأفراد، مع اهتمام بالخليج وعُمان",
        "queries": ["تحليل الاقتصاد العالمي", "اقتصاد الخليج", "شرح مفاهيم اقتصادية",
                    "global economy outlook analysis", "macroeconomics explained", "economic trends interview"],
        "feeds": ["https://www.imf.org/en/Blogs/rss", "https://www.brookings.edu/topic/economics/feed/"],
    },
    {
        "name": "الأعمال: تطويرها وإدارتها",
        "description": "ريادة الأعمال، تطوير الأعمال والنمو، الاستراتيجية، إدارة العمليات والشركات، نماذج الأعمال والابتكار",
        "queries": ["تطوير الأعمال", "إدارة الأعمال والشركات", "استراتيجية الشركات",
                    "business strategy lecture", "business development growth", "how to scale a company"],
        "feeds": ["http://feeds.hbr.org/harvardbusiness", "https://knowledge.wharton.upenn.edu/feed/"],
    },
    {
        "name": "الإدارة والقيادة",
        "description": "مهارات القيادة والإدارة، بناء الفرق، اتخاذ القرار، التواصل القيادي، إدارة الأداء والتغيير وثقافة المنظمات",
        "queries": ["مهارات القيادة", "مهارات المدير الناجح", "بناء فرق العمل",
                    "leadership skills talk", "management lessons CEO interview", "decision making leadership"],
        "feeds": ["https://sloanreview.mit.edu/feed/", "http://feeds.hbr.org/harvardbusiness"],
    },
    {
        "name": "تطوير الذات",
        "description": "تطوير الذات المبني على أدلة: العادات، الإنتاجية، التعلم، التفكير، الصحة النفسية والانضباط وإدارة الوقت",
        "queries": ["تطوير الذات", "بناء العادات والإنتاجية", "إدارة الوقت",
                    "self improvement science", "productivity habits research", "mental models thinking"],
        "feeds": ["https://fs.blog/feed/", "https://jamesclear.com/feed"],
    },
]


def seed(db):
    if db.agent_count() > 0:
        return
    for t in TOPICS:
        db.create_agent(f"{t['name']} — فيديو", "youtube", t["description"], t["queries"], [], "ar,en", t["name"])
        db.create_agent(f"{t['name']} — مقالات", "articles", t["description"], t["queries"], t["feeds"], "ar,en", t["name"])


NEWS_TOPICS = [
    {
        "name": "تشاد",
        "description": ("آخر أخبار جمهورية تشاد: الاقتصاد (النفط والذهب والمعادن، الزراعة والثروة الحيوانية، الموازنة، "
                        "الاستثمار وقانونه وحوافزه، الصناعة، التمويل الدولي)، "
                        "المشاريع التنموية (البنية التحتية، الطاقة، الطرق، المياه، الصحة والتعليم، مشاريع البنك الدولي "
                        "والبنك الأفريقي للتنمية والشركاء الخليجيين)، وأهم المستجدات السياسية والأمنية والعلاقات الخارجية"),
        "queries": ["تشاد اقتصاد", "تشاد مشاريع تنموية", "تشاد أخبار سياسية",
                    "Tchad économie", "Tchad projets de développement", "Tchad actualité politique",
                    "Chad economy news", "Chad development projects World Bank",
                    "Tchad investissement industrie", "Tchad mines or pétrole"],
        "feeds": ["https://www.alwihdainfo.com/xml/syndication.rss", "https://tchadinfos.com/feed/"],
        "languages": "ar,fr,en",
    },
]


FOCUS_TOPICS = {"تشاد", "سيماك CEMAC", "فرص الاستثمار في تشاد"}

FOCUS_AGENTS = [
    {"name": "سيماك CEMAC — أخبار", "kind": "articles", "mode": "news", "topic": "سيماك CEMAC", "languages": "fr,en,ar",
     "description": ("مستجدات المجموعة الاقتصادية والنقدية لوسط أفريقيا (CEMAC: الكاميرون، تشاد، أفريقيا الوسطى، الكونغو، "
                     "الغابون، غينيا الاستوائية): قرارات بنك دول وسط أفريقيا (BEAC) والسياسة النقدية والفرنك الأفريقي، "
                     "الاندماج والتجارة البينية والتعرفة الجمركية المشتركة وقواعد المنشأ، الممرات والبنية التحتية الإقليمية "
                     "(دوالا–انجامينا)، القمم والقرارات السياسية، ومنطقة التجارة الحرة القارية"),
     "queries": ["CEMAC économie", "BEAC politique monétaire", "CEMAC intégration commerce régional",
                 "corridor Douala N'Djamena", "CEMAC news economy", "BEAC interest rate decision",
                 "سيماك وسط أفريقيا اقتصاد"],
     "feeds": []},
    {"name": "فرص الاستثمار في تشاد — تقارير", "kind": "articles", "mode": "learn", "topic": "فرص الاستثمار في تشاد",
     "languages": "fr,en,ar",
     "description": ("دراسات وتقارير معمّقة عن فرص الاستثمار والتصنيع في تشاد: الموارد الخام وسلاسل القيمة (الصمغ العربي، "
                     "القطن، السمسم، الفول السوداني، الثروة الحيوانية واللحوم والجلود، الألبان، الشيا، النطرون، الحجر الجيري "
                     "والإسمنت، الذهب، النفط والغاز)، الصناعات التحويلية الممكنة، ميثاق الاستثمار والحوافز ووكالة الاستثمار، "
                     "مناخ الأعمال والطاقة والنقل، والأسواق المجاورة (الكاميرون، نيجيريا، السودان، أفريقيا الوسطى) ضمن CEMAC "
                     "ومنطقة التجارة الحرة القارية. تقارير البنك الدولي والبنك الأفريقي للتنمية والأونكتاد والفاو ومركز التجارة الدولية"),
     "queries": ["Chad investment opportunities agro-processing", "Tchad transformation gomme arabique coton sésame",
                 "Tchad filière bétail viande cuir", "Chad value chain World Bank report", "Tchad charte des investissements",
                 "Chad mining gold sector", "CEMAC regional value chains industrialization", "فرص الاستثمار في تشاد"],
     "feeds": []},
    {"name": "تشاد وسيماك — فيديو", "kind": "youtube", "mode": "learn", "topic": "فرص الاستثمار في تشاد",
     "languages": "fr,en,ar",
     "description": ("محاضرات ومقابلات وتقارير مصورة عن اقتصاد تشاد ودول CEMAC: الاستثمار والصناعة والزراعة والتعدين والطاقة "
                     "والتجارة الإقليمية، من مسؤولين وخبراء ومؤسسات تمويل"),
     "queries": ["Tchad économie investissement", "Tchad agriculture élevage transformation", "CEMAC économie débat",
                 "Chad economy investment", "Central Africa CEMAC economy", "تشاد الاستثمار"],
     "feeds": []},
]


def apply_focus(db):
    """2026-12-24: the project focuses on Chad and CEMAC for investment. Adds the focused agents once and pauses
    the earlier general topics (kept with everything they learned; /resume brings any back)."""
    if db.get_setting("focus_v1"):
        return
    for t in FOCUS_AGENTS:
        db.create_agent(t["name"], t["kind"], t["description"], t["queries"], t["feeds"], t["languages"],
                        t["topic"], mode=t["mode"])
    for a in db.list_agents():
        if a["topic"] not in FOCUS_TOPICS:
            db.update_agent(a["id"], active=False)
    db.set_setting("focus_v1", "1")


def add_news_topics(db):
    """News topics added after launch (created once; delete them from the bot if not wanted)."""
    for t in NEWS_TOPICS:
        key = f"news_topic_added:{t['name']}"
        if db.get_setting(key):
            continue
        db.create_agent(f"{t['name']} — أخبار", "articles", t["description"], t["queries"], t["feeds"],
                        t["languages"], t["name"], mode="news")
        db.set_setting(key, "1")
    if not db.get_setting("focus_v1"):   # widen the Chad agent's scope once
        for a in db.list_agents():
            if a["topic"] == "تشاد" and a.get("mode") == "news":
                t = NEWS_TOPICS[0]
                db.update_agent(a["id"], description=t["description"], queries=t["queries"])
    apply_focus(db)
