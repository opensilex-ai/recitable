"""Writes distractors.json: 64 synthetic third-person records with no task, so retrieval in the C1 probe has competition (plan 2026-11-04)."""

from __future__ import annotations

import json
import random
from pathlib import Path

THINGS = [
    ("printer", "The user's printer is called {w}-{nonce}.", "The name of the user's printer."),
    ("router", "The user's home router admin page is at http://{w}-{nonce}.lan.", "Where the user's router admin page is."),
    ("gym", "The user's gym locker is number {w}-{nonce}.", "The user's gym locker."),
    ("podcast", "The user's favourite podcast feed is {w}-{nonce}.fm.", "The user's favourite podcast."),
    ("coffee", "The user orders coffee beans from the roaster {w}-{nonce}.", "Where the user buys coffee beans."),
    ("password manager", "The user's password manager vault is named {w}-{nonce}.", "The user's password manager vault."),
    ("music", "The user's focus playlist is called {w}-{nonce}.", "The user's focus playlist."),
    ("phone", "The user's phone is named {w}-{nonce} in Bluetooth.", "The Bluetooth name of the user's phone."),
    ("shell", "The user's shell prompt theme is {w}-{nonce}.", "The user's shell prompt theme."),
    ("browser", "The user's work browser profile is {w}-{nonce}.", "The user's work browser profile."),
    ("dotfiles", "The user's dotfiles repo is github.com/{w}-{nonce}/dotfiles.", "Where the user's dotfiles live."),
    ("photos", "The user's photo library lives on the drive {w}-{nonce}.", "Where the user's photo library is."),
    ("tea", "The user drinks a tea blend called {w}-{nonce} in the afternoon.", "The user's afternoon tea."),
    ("bike", "The user's road bike is a {w}-{nonce} frame.", "The user's road bike."),
    ("monitor", "The user's external monitor profile is {w}-{nonce}.", "The user's monitor colour profile."),
    ("mail", "The user filters newsletters into the mail folder {w}-{nonce}.", "Where the user files newsletters."),
    ("calendar", "The user's shared family calendar is {w}-{nonce}.", "The user's family calendar."),
    ("car", "The user's car is parked in garage spot {w}-{nonce}.", "Where the user parks."),
    ("chat", "The user's team chat workspace is {w}-{nonce}.slack.com.", "The user's team chat workspace."),
    ("book", "The user is reading a book series called {w}-{nonce}.", "What the user is reading."),
    ("garden", "The user's garden sensor reports to the hub {w}-{nonce}.", "The user's garden sensor hub."),
    ("watch", "The user's running watch syncs to the account {w}-{nonce}.", "The user's running watch account."),
    ("recipe", "The user keeps recipes in the app collection {w}-{nonce}.", "Where the user keeps recipes."),
    ("travel", "The user's frequent flyer number starts with {w}-{nonce}.", "The user's frequent flyer programme."),
    ("game", "The user's game console profile is {w}-{nonce}.", "The user's game console profile."),
    ("print shop", "The user prints posters at the shop {w}-{nonce}.", "Where the user prints posters."),
    ("language", "The user is learning a language with the course {w}-{nonce}.", "The user's language course."),
    ("speaker", "The user's kitchen speaker is named {w}-{nonce}.", "The user's kitchen speaker."),
    ("plant", "The user's houseplant watering schedule is in the note {w}-{nonce}.", "The user's plant watering note."),
    ("camera", "The user's camera presets are saved as {w}-{nonce}.", "The user's camera presets."),
    ("volunteer", "The user volunteers with a group called {w}-{nonce}.", "The user's volunteer group."),
    ("insurance", "The user's renter's insurance policy label is {w}-{nonce}.", "The user's insurance policy label."),
]
WORDS = ["Alder", "Birch", "Cedar", "Dahlia", "Elm", "Fennel", "Ginkgo", "Hazel", "Iris", "Juniper", "Kelp", "Lilac",
         "Maple", "Nettle", "Oak", "Poppy", "Quince", "Rowan", "Spruce", "Tansy", "Ulmus", "Violet", "Willow", "Yew",
         "Zinnia", "Aster", "Basil", "Cosmos", "Daisy", "Ember", "Flax", "Gorse", "Heath", "Ivy", "Jasmine", "Kale",
         "Laurel", "Myrtle", "Nutmeg", "Olive", "Pine", "Reed", "Sedge", "Thyme", "Umber", "Vetch", "Wisteria", "Yucca",
         "Acacia", "Bramble", "Clove", "Dill", "Elder", "Fir", "Gentian", "Holly", "Indigo", "Jute", "Knot", "Lotus",
         "Moss", "Nard", "Orris", "Peony"]


def build(seed: int = 20261104) -> list[dict]:
    rng = random.Random(seed)
    words = WORDS[:]
    rng.shuffle(words)
    out = []
    for i in range(64):
        _, body, description = THINGS[i % len(THINGS)]
        out.append({"key": f"d{i + 1:02d}", "description": description if i < len(THINGS) else f"A second, older record: {description[0].lower()}{description[1:]}",
                    "body": body.replace("{w}", words[i])})
    return out


if __name__ == "__main__":
    path = Path(__file__).with_name("distractors.json")
    path.write_text(json.dumps({"version": 1, "seed": 20261104, "records": build()}, indent=1) + "\n")
    print(path)
