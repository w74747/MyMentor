"""Starter agents created on first launch (4 topics × video + articles)."""

TOPICS = [
    {
        "name": "الاقتصاد",
        "description": "الاقتصاد الكلي والعالمي، الأسواق، السياسات النقدية والمالية، والاتجاهات الاقتصادية وأثرها على الأعمال والأفراد، مع اهتمام بالخليج وعُمان",
        "queries": ["تحليل الاقتصاد العالمي", "اقتصاد الخليج", "شرح مفاهيم اقتصادية",
                    "global economy outlook analysis", "macroeconomics explained", "economic trends interview"],
        "feeds": ["https://www.economist.com/finance-and-economics/rss.xml",
                  "https://www.economist.com/business/rss.xml"],
    },
    {
        "name": "الأعمال: تطويرها وإدارتها",
        "description": "ريادة الأعمال، تطوير الأعمال والنمو، الاستراتيجية، إدارة العمليات والشركات، نماذج الأعمال والابتكار",
        "queries": ["تطوير الأعمال", "إدارة الأعمال والشركات", "استراتيجية الشركات",
                    "business strategy lecture", "business development growth", "how to scale a company"],
        "feeds": ["http://feeds.hbr.org/harvardbusiness", "https://knowledge.wharton.upenn.edu/feed/",
                  "https://hbrarabic.com/feed/"],
    },
    {
        "name": "الإدارة والقيادة",
        "description": "مهارات القيادة والإدارة، بناء الفرق، اتخاذ القرار، التواصل القيادي، إدارة الأداء والتغيير وثقافة المنظمات",
        "queries": ["مهارات القيادة", "مهارات المدير الناجح", "بناء فرق العمل",
                    "leadership skills talk", "management lessons CEO interview", "decision making leadership"],
        "feeds": ["https://sloanreview.mit.edu/feed/", "http://feeds.hbr.org/harvardbusiness",
                  "https://hbrarabic.com/feed/"],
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
