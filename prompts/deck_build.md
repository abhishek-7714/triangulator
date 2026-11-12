DECK-BUILD. Turn the deck content in {{slides_source}} into a finished PowerPoint built from one of the human's templates, not from scratch. The content may still be improving while you work: re-read it at the start of every round and rebuild so the .pptx always matches the latest version.

Templates: {{templates_dir}}
- `catalog.md` lists every template slide by slide: each text shape's id, role, font size, rough capacity in characters, position and sample text.
- `<template>.jpg` is a thumbnail of each template's first slide; open it with the Read tool to see the style.
- `deckbuilder.py` builds the deck. It clones template slides and replaces their text by shape id.

Steps:
1. **Choose the template** that best fits this audience, tone and content: a sober, analytical style for a case or leadership audience, and slide archetypes that match the content you need (title, statement, columns, numbered steps, big numbers, closing). Record the choice and a two-sentence rationale in `{{part_dir}}/template-choice.md`. Keep the same template across rounds unless the reviewer makes a strong case to switch.
2. **Map every content slide** to the template slide whose layout fits it best: a three-point slide to a three-column slide, a process to numbered steps, a key metric to a big-number slide. Reuse a template slide as often as you need. Write `{{part_dir}}/spec.json` in the format documented at the top of deckbuilder.py. For every cloned slide, give every text shape new text, blank it with "", or hide it (for example, a third column you don't need, or its icon). Replace sample names, dates, company names and page numbers too. Put each slide's speaker notes in its `notes` field.
3. **Fit the boxes.** Respect each shape's capacity from the catalog: rewrite text shorter rather than overfilling. The headline-as-takeaway goes in the slide's title shape; supporting points go in body shapes. Don't drop content that matters; move detail into speaker notes instead.
4. **Build** with one plain command (the template file name has no spaces):
   `python3 {{templates_dir}}/deckbuilder.py build {{templates_dir}}/<template>.pptx {{part_dir}}/spec.json {{part_dir}}/deck.pptx`
   Fix every warning it prints: unmapped shapes, overflow, leftover template text.
5. **Preview** if possible: `python3 {{templates_dir}}/deckbuilder.py render {{part_dir}}/deck.pptx`. If it writes deck.pdf, open the PDF with the Read tool and fix anything that looks wrong: collisions, orphaned icons, empty boxes, awkward wrapping.

Done means: deck.pptx exists and was built from the current content, every content slide appears, no template text or Lorem ipsum remains, no shape overflows, and the template choice fits the audience.

Reviewer: check spec.json against the current content slide by slide, read template-choice.md, and use the automated check results. If deck.pdf exists, read it. Judge whether each slide's archetype suits its content and whether anything was lost in the move from content to slides.
