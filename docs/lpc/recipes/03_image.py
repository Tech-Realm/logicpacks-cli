"""Recipe 3: generate a picture with your own key or with LogicPacks credits (the same as `lpc gen image`).

    python 03_image.py                 # mock mode: shows both routes, writes a small PNG
    python 03_image.py --real          # real: shows who would pay and the price, makes nothing
    python 03_image.py --real --yes    # real: makes the picture (your own key pays, else credits)

Own keys stay in this computer's vault and are never sent to LogicPacks. Credits are used only when you have no key for
it, you are signed in, and the LogicPacks API answers.
Exit codes: 0 done.
"""
import os
import sys

REAL = "--real" in sys.argv
GO = not REAL or "--yes" in sys.argv
if not REAL:
    os.environ["LOGICPACKS_MOCK"] = "1"

import logicpacks as lpc  # noqa: E402


def main():
    OUT = "lpc-cookbook-out"
    os.makedirs(OUT, exist_ok=True)
    prompt = "a lighthouse at dawn, watercolor"

    if hasattr(lpc, "gen"):
        # lpc.gen: local-first. how() says who pays for a picture and a video right now.
        print(lpc.gen.how())
        print(lpc.gen.image(prompt, dry_run=True))                 # price and payer; makes nothing
        if GO:
            img = lpc.gen.image(prompt, out=os.path.join(OUT, "credits.png"))
            print(img, "paid by:", img.paid_by)
        if not REAL:
            # Own key route. In mock mode add_own() asks for nothing and stores nothing. For real:
            #   lpc.keys.add_own("openai", kind="media")              (hidden prompt, or value=os.environ["OPENAI_API_KEY"])
            lpc.keys.add_own("openai", kind="media")
            img = lpc.gen.image(prompt, pay="own", out=os.path.join(OUT, "own-key.png"))
            print(img, "paid by:", img.paid_by)
    else:
        # Older SDK: lpc.image goes through the LogicPacks gateway (credits, or your own key registered there).
        print(lpc.image(prompt, dry_run=True))                      # the price first
        if GO:
            img = lpc.image(prompt)
            img.save(os.path.join(OUT, "credits.png"))
            print(img)

    if GO:
        made = [f for f in os.listdir(OUT) if f.endswith(".png")]
        assert made and all(os.path.getsize(os.path.join(OUT, f)) > 0 for f in made), "no picture was written"
        print("wrote:", ", ".join(sorted(made)))


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
