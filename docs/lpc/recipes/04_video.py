"""Recipe 4: generate a video and wait for it (the same as `lpc gen video`).

    python 04_video.py                 # mock mode
    python 04_video.py --real          # real: the price and who would pay, makes nothing
    python 04_video.py --real --yes    # real: makes it (your Replicate key pays, else credits) and waits

The call shows a progress bar and returns when the video is done. If your script stops while it renders, pick it up
later with lpc.video_result(video_id).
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
    prompt = "slow waves on a beach at dusk"
    out = os.path.join(OUT, "waves.mp4")

    gen = lpc.gen if hasattr(lpc, "gen") else None
    if gen:
        print(gen.video(prompt, seconds=4, dry_run=True))          # price and payer; makes nothing
    else:
        print(lpc.video(prompt, seconds=4, dry_run=True))

    if GO:
        if gen:
            vid = gen.video(prompt, seconds=4, out=out)            # waits until done
            print(vid, "paid by:", vid.paid_by)
        else:
            vid = lpc.video(prompt, seconds=4)                     # waits until done (progress bar)
            vid.save(out)
            print(vid)
        vid_id = getattr(vid, "id", None)
        if vid_id:
            print("picked up again by id:", lpc.video_result(vid_id))
        assert os.path.exists(out), "the video was not written"
        print("wrote:", out)


if __name__ == "__main__":
    try:
        main()
    except lpc.Error as e:          # LogicPacks errors are one plain sentence: show it, exit 1
        sys.exit("LogicPacks: %s" % e)
