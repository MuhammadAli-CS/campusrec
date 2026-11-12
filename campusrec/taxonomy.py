"""One fixed set of topics for every event, whatever the source called it.

Sources use hundreds of inconsistent tags ("Dialogue/ Discussion", "cashum", "#FromtheBrink").
Mapping them, plus the event text, onto ~25 canonical topics gives the UI filters and the
interest chips something stable to key on, independent of word overlap.
"""
from __future__ import annotations

import re

# topic -> words/phrases that imply it (matched as whole words, case-insensitive)
TOPICS: dict[str, list[str]] = {
    "AI & data": ["ai", "artificial intelligence", "machine learning", "deep learning", "llm", "llms",
                  "neural", "data science", "nlp", "computer vision", "robotics", "robot"],
    "tech & coding": ["coding", "programming", "software", "hackathon", "computer science", "developer",
                      "cybersecurity", "web dev", "app", "github", "open source", "engineering"],
    "startups": ["startup", "startups", "entrepreneurship", "entrepreneur", "founder", "founders",
                 "venture", "pitch", "elab", "eship", "incubator"],
    "career": ["career", "careers", "recruiting", "internship", "internships", "resume", "employer",
               "info session", "information session", "networking", "job", "jobs", "hiring", "interview"],
    "research & talks": ["research", "seminar", "lecture", "colloquium", "symposium", "talk", "keynote",
                         "panel", "webinar", "thesis", "dissertation", "poster session", "conference"],
    "finance & business": ["finance", "investing", "investment", "banking", "trading", "consulting",
                           "business", "economics", "accounting", "marketing"],
    "science": ["physics", "chemistry", "biology", "astronomy", "math", "mathematics", "neuroscience",
                "genetics", "ecology", "geology", "biodiversity", "conservation", "birds", "nature"],
    "sustainability": ["sustainability", "climate", "environment", "environmental", "energy", "recycling",
                       "green", "caclimate", "extinction"],
    "health & wellness": ["wellness", "wellbeing", "mental health", "mindfulness", "meditation", "yoga",
                          "therapy", "health", "self-care", "stress", "sleep"],
    "fitness & sports": ["fitness", "workout", "gym", "running", "run", "athletic", "athletics", "sports",
                         "soccer", "basketball", "hockey", "football", "volleyball", "tennis", "swim",
                         "climbing", "intramural", "game day", "match"],
    "outdoors": ["outdoor", "outdoors", "hiking", "hike", "camping", "kayaking", "canoeing", "trail",
                 "gorge", "ski", "skiing", "backpacking", "cornell outdoor education", "coe"],
    "music": ["music", "concert", "band", "orchestra", "choir", "jazz", "a cappella", "acappella",
              "recital", "dj", "open mic", "singing", "symphony"],
    "dance": ["dance", "dancing", "ballet", "hip hop", "salsa", "bhangra", "ballroom", "choreography"],
    "theater & film": ["theater", "theatre", "film", "movie", "screening", "cinema", "play", "musical",
                       "improv", "comedy", "documentary", "acting"],
    "arts & crafts": ["art", "arts", "exhibit", "exhibition", "gallery", "painting", "museum", "craft",
                      "crafts", "pottery", "drawing", "photography", "sketch", "design", "fromthebrink",
                      "jewelry", "knitting", "crochet", "diy", "making", "fashion"],
    "shopping & markets": ["market", "pop up", "pop-up", "sale", "thrift", "shop", "fair", "bazaar"],
    "food & drink": ["food", "pizza", "snacks", "refreshments", "lunch", "dinner", "breakfast", "brunch",
                     "boba", "bagels", "donuts", "cookies", "catered", "dessert", "potluck", "bake sale",
                     "food/drink", "coffee", "tea", "cooking", "barbecue", "bbq", "free food"],
    "social": ["social", "mixer", "party", "game night", "games", "board games", "trivia", "jeopardy",
               "karaoke", "hangout", "fun", "meet and greet", "welcome", "celebration", "halloween",
               "holiday", "thanksgiving", "night", "spa"],
    "cultural": ["cultural", "culture", "heritage", "international", "diwali", "lunar new year",
                 "latinx", "asian", "african", "south asian", "language", "diversity", "identity",
                 "lgbtq", "queer", "black", "indigenous", "jewish", "muslim", "hindu"],
    "faith": ["faith", "religion", "religious", "spirituality", "spiritual", "worship", "prayer", "bible",
              "church", "chapel", "hillel", "shabbat", "ramadan", "mass", "sabbath"],
    "volunteering": ["volunteer", "volunteering", "service", "community service", "outreach", "donation",
                     "fundraiser", "charity", "cleanup", "mentoring", "tutoring"],
    "politics & society": ["politics", "political", "policy", "government", "democracy", "election",
                           "activism", "advocacy", "justice", "human rights", "law", "debate", "dialogue",
                           "discussion"],
    "writing & reading": ["writing", "poetry", "book", "books", "reading", "author", "literature",
                          "journalism", "book club", "fiction", "novel", "storytelling"],
    "gaming": ["gaming", "esports", "video game", "video games", "smash", "league of legends", "valorant",
               "minecraft", "chess", "tabletop", "d&d"],
    "club meeting": ["meeting", "general body", "gbm", "g-body", "gbody", "open meeting", "private meeting",
                     "club meeting", "weekly meeting", "office hours", "e-board", "eboard"],
    "workshop": ["workshop", "training", "class", "tutorial", "bootcamp", "skills", "how to", "learn"],
}

# Source tags that mean nothing about the topic.
IGNORED_TAGS = {"open event", "private event", "free", "community",
                "campus life", "student life", "public engagement", "special event", "funded by gpsafc",
                "cornell in new york state", "graduate school", "undergraduate", "graduate", "staff",
                "faculty", "alumni", "online", "in person", "hybrid"}

_PATTERNS = {
    topic: re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.I)
    for topic, words in TOPICS.items()
}


def classify(title: str, categories: list[str], description: str = "", organizer: str = "") -> list[str]:
    """Canonical topics for an event. Title, tags and organizer count fully; the description
    only adds a topic if it mentions it more than once (descriptions ramble)."""
    strong = " | ".join([title, organizer or "", *(c for c in categories if c.strip().lower() not in IGNORED_TAGS)])
    found = {topic for topic, pat in _PATTERNS.items() if pat.search(strong)}
    desc = description[:2000]
    for topic, pat in _PATTERNS.items():
        if topic not in found and len(pat.findall(desc)) >= 2:
            found.add(topic)
    # "Learn" and "class" are everywhere; only call it a workshop if nothing more specific fits.
    if "workshop" in found and len(found) > 1 and not re.search(r"\bworkshop|training|bootcamp\b", strong, re.I):
        found.discard("workshop")
    return sorted(found)


def topics_for_interests(interests: str) -> list[str]:
    """Map a student's free-text interests onto the same topics."""
    return classify(interests, [])
