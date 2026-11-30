# HappyPet Pinterest pin rules

Written 2026-11-30. Before this file, HappyPet's pin rules lived only in code and in the
Stage 1 routine: `generate_pin_images.py` (artwork), `find_pin_desc_problems` in
`generate_posts.py` (description gate), and step 2 of
`.claude/skills/happypet-stage1/SKILL.md` (the one-line `LOOP/pindesc.txt`). This file
writes the visibility rules down. It changes none of those, and nothing in the pipeline
reads it yet. `docs/` is in `_config.yml`'s `exclude:` list, so Jekyll does not publish it.

## How a HappyPet pin is put together today
- Pin title = the article title.
- Pin description = the article's front matter `description` (the `pindesc.txt` line).
- Artwork = product photo, category chip, the title (wrapped, at most 3 lines), the
  description (at most 3 lines), and a "See Our Picks" button.
- Destination = the article URL with `utm_source=pinterest&utm_medium=social&utm_campaign=pin`.

## Pinterest visibility rules (added 2026-11-30)
Source: Pinterest Create email "Give your Pins more chances to be seen", 2026-11-29. Each tip
is quoted, then turned into checks. Nothing here comes from the email's linked guide, which
was not opened. Lines marked (house) are our own judgement added to make a tip checkable,
not Pinterest's words.

1. **Use the words people search for.** Email: "Clear, specific titles and descriptions help
   your Pins surface when people are looking for exactly the ideas, products or inspiration
   you share."
   - The article title, and so the pin title, contains the topic's `keyword` (from
     `stage1_cli.py next-topic`) in plain words, for example "Snuffle Mats for Dogs". (house)
   - `pindesc.txt` contains the same keyword phrase, or its singular form, once. (house)
   - Keep the keyword near the front of the title. "Warm & Cozy: Top Heated Outdoor Cat
     Houses" puts three non-search words before it. (house)
   - Which terms pet owners type on Pinterest is unverified. The `keyword` field is the best
     source on hand; get Pinterest search-suggestion research before changing how keywords
     are chosen.
2. **Refresh what is already resonating.** Email: "Revisit high-performing Pins with updated
   creative, timely details or a new destination, especially ahead of seasonal moments."
   (The email has a dash before "especially"; a comma stands in for it here.)
   - A refresh is a NEW pin for an article that already performs, using one or more of the
     email's three levers: updated creative (a new image), timely details (a new seasonal
     description), or a new destination.
   - A new board is not one of the email's levers. Treat it as a separate test. (house)
   - A refreshed image needs a new file path. `pin_ledger.py` refuses the same image for the
     same post on the same board, and treats an image regenerated at the same URL as the
     same image.
   - Pick refresh candidates from per-pin results (saves and outbound clicks from Pinterest
     Analytics, or Pinterest-sourced sessions per article in site analytics), never from a
     guess. No such results are pulled anywhere today (2026-11-30), so say so rather than
     refreshing at random.
   - Have the refresh live at least 4 weeks before the article's season (winter coats and
     heated cat houses in October, advent calendars in early November, hot-pavement boots in
     May). (house: the 4-week lead)
3. **Make the whole pin tell the same story.** Email: "When the image, title, description and
   landing page all clearly align, people know what to expect before they click."
   - Artwork text, pin title, description and the article describe the same product type and
     the same reason to click.
   - The title on the artwork reads complete. If the 3-line wrap would cut it, shorten the
     title. Never ship a title cut mid-phrase. (house)
   - Every product shown in the pin photo appears in the article's picks. (house)
   - A price, size or claim in the description appears in the article with the same value.
     (house)
   - Check: open the rendered pin image beside the article before staging.
