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
        "description": ("آخر أخبار جمهورية تشاد: الاقتصاد (النفط، الزراعة، الموازنة، الاستثمار، التمويل الدولي)، "
                        "المشاريع التنموية (البنية التحتية، الطاقة، الطرق، المياه، الصحة والتعليم، مشاريع البنك الدولي "
                        "والبنك الأفريقي للتنمية والشركاء الخليجيين)، وأهم المستجدات السياسية والأمنية والعلاقات الخارجية"),
        "queries": ["تشاد اقتصاد", "تشاد مشاريع تنموية", "تشاد أخبار سياسية",
                    "Tchad économie", "Tchad projets de développement", "Tchad actualité politique",
                    "Chad economy news", "Chad development projects World Bank"],
        "feeds": ["https://www.alwihdainfo.com/xml/syndication.rss", "https://tchadinfos.com/feed/"],
        "languages": "ar,fr,en",
    },
]


def add_news_topics(db):
    """News topics added after launch (created once; delete them from the bot if not wanted)."""
    for t in NEWS_TOPICS:
        key = f"news_topic_added:{t['name']}"
        if db.get_setting(key):
            continue
        db.create_agent(f"{t['name']} — أخبار", "articles", t["description"], t["queries"], t["feeds"],
                        t["languages"], t["name"], mode="news")
        db.set_setting(key, "1")
