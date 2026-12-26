"""A small real example for the prompt registry: name the reason in a customer's complaint."""
from . import db
from .config_store import publish_team

PROMPT, DATASET = "refund-reason", "Refund reasons (12 messages)"
LABELS = ["missing", "wrong", "damaged", "cold", "late", "other"]
TEMPLATES = [
    ("First version", "Classify this customer message as one of: missing, wrong, damaged, cold, late, other.\nMessage: {{message}}\nReply with one word."),
    ("Defines each reason and covers Hindi", """You sort complaints for a food delivery company. The message may be English, Hindi or Hinglish.

missing: an item that was paid for did not come
wrong: a different item came
damaged: spilled, crushed, leaking or spoiled packaging or food
cold: the food was not hot
late: the delivery took too long
other: anything else, including questions and praise

If there are several problems, pick the one the customer complains about most.
Message: {{message}}
Reply with exactly one word from the list."""),
    ("Shorter, but forgets to give the list", "What is wrong with this order? Answer in one word.\n{{message}}"),
]
MESSAGES = [
    ("The biryani was stone cold when it reached me.", "cold"),
    ("I ordered two rolls and only one was in the bag.", "missing"),
    ("You sent chicken but I asked for paneer!", "wrong"),
    ("Dal poori tarah gir gayi thi, packet phata hua tha.", "damaged"),
    ("Khana ek ghanta late aaya, bacche bhookhe so gaye.", "late"),
    ("रोटी एकदम ठंडी थी।", "cold"),
    ("कोल्ड ड्रिंक तो आई ही नहीं।", "missing"),
    ("मैंने डोसा माँगा था, इडली भेज दी।", "wrong"),
    ("Do you deliver to Whitefield after 11 pm?", "other"),
    ("Food was fine but it took 95 minutes instead of 30.", "late"),
    ("The cake box was crushed and the icing was everywhere.", "damaged"),
    ("Rider was very polite, thank you!", "other"),
]


async def add_sample(team_id: str) -> None:
    """Give a team the prompt with three versions, and the labelled dataset."""
    p = await db.pool()
    async with p.acquire() as c, c.transaction():
        pid = await c.fetchval("insert into prompts (team_id, name, live_version) values ($1::uuid,$2,1) returning id", team_id, PROMPT)
        await c.executemany("insert into prompt_versions (prompt_id, version, note, template, variables, was_live) values ($1,$2,$3,$4,'{message}',$5)",
                            [(pid, i, note, t, i == 1) for i, (note, t) in enumerate(TEMPLATES, 1)])
        did = await c.fetchval("insert into datasets (team_id, name, labels) values ($1::uuid,$2,$3) returning id", team_id, DATASET, LABELS)
        await c.executemany("insert into dataset_items (dataset_id, position, variables, expected) values ($1,$2,$3,$4)",
                            [(did, i, {"message": m}, label) for i, (m, label) in enumerate(MESSAGES)])
    await publish_team(team_id)
