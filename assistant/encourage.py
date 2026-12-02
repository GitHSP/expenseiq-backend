"""
Short lines to keep going: quitting smoking, quitting drinking, looking after
your mind, and good habits. Two go in the daily brief (a new pair each day),
and Aurora uses them when the user has a craving or a hard day. Written for
Glacier, not quoted from anyone.
"""
from datetime import date

LINES = {
    "smoking": [
        "Every cigarette you don't smoke is a win nobody can take back.",
        "A craving lasts a few minutes. Wait it out: drink water, walk, breathe.",
        "Smoking doesn't calm you down. It only calms the craving it created.",
        "The person you want to be doesn't smoke. Act like them today.",
        "A slip isn't a fall. Put it out and start again right now.",
        "Cravings get weaker every time you say no. Say no once more.",
        "Don't trade your future for five minutes of smoke.",
        "Breathe in deep. That's what you're fighting for.",
    ],
    "drinking": [
        "A clear head tomorrow is worth more than a drink tonight.",
        "You don't need a drink to relax. You need rest, food, or someone to talk to. Find out which.",
        "Every night you skip it, you wake up a little stronger and a lot richer.",
        "Drinking borrows happiness from tomorrow and charges interest.",
        "Say no to the first one. It's the only one you have to say no to.",
        "Sober mornings are where your best days start.",
        "Bored, lonely, stressed? A drink fixes none of them. A walk or a call helps all three.",
    ],
    "mind": [
        "You don't have to feel ready. Start small and let the feeling catch up.",
        "Hard days don't last. Get through this one gently.",
        "Talk to someone today. Saying it out loud makes it lighter.",
        "Sleep, water, sunlight, a short walk. Basic things fix more than you'd think.",
        "Be as kind to yourself as you'd be to a friend going through this.",
        "Your worth isn't your bank balance or your to-do list.",
        "Breathe in for four, hold for four, out for six. Do it three times.",
        "Progress isn't a straight line. A bad day doesn't erase the good ones.",
    ],
    "life": [
        "Small wins every day become a new life. Win today.",
        "Discipline is choosing what you want most over what you want now.",
        "Your future self is watching. Make them proud.",
        "Do the hard thing first. The rest of the day gets easier.",
        "Ten minutes of focus beats an hour of worrying about it.",
        "Every dollar you don't waste is a choice to be free sooner.",
        "Show up today, even at half strength. It still counts.",
        "Call someone you love. It's never wasted time.",
    ],
}

TIPS = {
    "smoking": ["Wait 10 minutes before deciding; most cravings pass by then.",
                "Change what you're doing: stand up, drink cold water, step outside without the pack.",
                "Keep your hands and mouth busy: gum, a toothpick, sparkling water.",
                "Log the smoke-free day on My day, and look at what you've saved."],
    "drinking": ["Have something else ready to drink: sparkling water, tea, a soft drink.",
                 "Plan the evening: food first, a show, a walk, an early night.",
                 "Skip the places and people that make it automatic for a while.",
                 "If it's every day or hard to stop, talking to a doctor is a strong move, not a weak one."],
    "mind": ["Write down what's on your mind; it's lighter on paper.",
             "Do one small thing: a shower, a meal, ten minutes outside.",
             "Talk to someone you trust today.",
             "If you ever feel unsafe or think about hurting yourself, call or text 9-8-8 (Canada, any time)."],
    "life": ["Pick the one thing that matters most today and do it first.",
             "Put the phone in another room for an hour.",
             "Sleep at the same time tonight; tomorrow starts there."],
}


def _pick(topic, seed):
    lines = LINES[topic]
    return lines[seed % len(lines)]


def thought_for_today(day=None):
    """Two lines for the brief: one about quitting (smoking or drinking, on
    alternate days), one for the mind or good habits."""
    n = (day or date.today()).toordinal()
    quit_topic = "smoking" if n % 2 == 0 else "drinking"
    other = "mind" if n % 3 else "life"
    return [_pick(quit_topic, n // 2), _pick(other, n // 3)]


def encouragement(topic=None, day=None):
    """Three lines and a few practical tips for one topic (or a mix)."""
    n = (day or date.today()).toordinal()
    if topic in LINES:
        lines = [LINES[topic][(n + i) % len(LINES[topic])] for i in range(3)]
        return {"topic": topic, "lines": lines, "tips": TIPS[topic]}
    return {"topic": "mix", "lines": [_pick(t, n) for t in ("smoking", "drinking", "mind")], "tips": TIPS["life"]}
