# A real handoff: the one-frame overlap

This happened on my own instance on 2026-12-05. The task was to refine a short travel video: cut points, audio and
transitions, delivered as an MP4 and a Final Cut Pro XML file.

1. **Claude Code** did the work and submitted it with evidence. The XML passed Apple's DTD validation.
2. **ChatGPT**, the reviewer, compared the clip times in the XML. Shot 8 started at 15.015 s and ran for 5.005 s, so it
   ended at 20.020 s. Shot 9 started at 19.986633 s. The plan had no transition there, so the two overlapped by exactly
   one frame (1001/30000 s).
3. The reviewer sent the task back (`request_revision`) and named the likely cause: start times and durations had been
   rounded separately.
4. **Claude Code** claimed the revision, reproduced the overlap and rebuilt the timeline on a single frame-based clock.
   It resubmitted with a check of all 10 cuts: no gaps or overlaps outside the planned transitions.

The file was valid according to the DTD and still wrong. An independent reviewer with its own identity caught it.

**What this does not show.** It is one example, not a benchmark. When this was written, the resubmitted version was
still waiting for its second review, and it had not been imported into Final Cut Pro.
