---
name: explain-with-diagram
description: Explain a system, flow, comparison or set of numbers with a picture drawn inside the answer (an inline SVG diagram, a small HTML page with steps, or a chart block) instead of a wall of prose. Use when the user asks "explain how X works", "show me", "draw", "compare these", or when the answer has more than three moving parts, a sequence, a hierarchy or numbers worth seeing.
version: 1.0.0
category: writing
tags: [explain, diagram, svg, chart, visual]
status: published
source: imported
---

## When to Use

The answer has a shape that text hides: components talking to each other, a
request travelling through layers, a decision with branches, a timeline, a
before/after, or a handful of numbers that only mean something side by side.
Also when the user says "explain it visually", "draw it", "show me the flow"
or "make me a slide". Skip it for a one-line fact, for code the user will
paste, and for anything that is already a table of fewer than five rows.

Studio draws three kinds of fenced block inside a reply:

- ```` ```svg ```` and ```` ```html ```` blocks get a **Run** button and render
  in a sandboxed frame (inline script allowed, no network, no outside files).
- ```` ```chart ```` blocks take JSON
  `{"type":"bar|line|pie|area","title":"…","x":["…"],"series":[{"name":"…","values":[1,2]}],"unit":"…"}`
  and render as a themed chart with a "Show data" table.
- Mermaid is shown as source only: do not rely on it as the picture.

## Procedure

1. **Pick the one idea the picture must carry.** Write it as a sentence first
   ("the cache sits between the API and the database and only writes go
   through"). If you cannot write that sentence, you are not ready to draw.
2. **Choose the form from the shape of the idea:**
   - parts and connections, layers, a pipeline -> SVG boxes and arrows;
   - steps the reader walks through, or a short deck -> HTML with one section
     per step (`<section>` blocks, a "Next" button is optional);
   - quantities, trends, shares -> a `chart` block;
   - a decision -> SVG tree, left to right, questions in diamonds or pills.
3. **Draw small and legible.** At most about 9 boxes or 6 steps per picture;
   split anything bigger into two pictures. Use a `viewBox` (for example
   `0 0 720 360`) with `width="100%"`, system fonts, 14-16 px labels, and
   `currentColor` or neutral greys plus one accent colour so it reads in both
   light and dark themes. Label every arrow that is not obvious.
4. **Keep it self-contained.** No external images, fonts, CDNs or fetch calls:
   the frame has no network. Inline everything, keep scripts short, and make
   the static view meaningful even if a script fails.
5. **Write the text around it.** One or two sentences before the block saying
   what to look at, the block, then the details the picture cannot show
   (numbers, caveats, sources). The prose should not repeat the picture.
6. **Use real values only.** Charts and labels come from the conversation,
   tool results or files you read; never invent numbers to make a chart look
   full. Mark estimates as estimates in the label.

## Pitfalls

- A diagram that needs a legend longer than itself: simplify the boxes.
- Overlapping labels from hand-placed coordinates: lay boxes on a grid
  (columns every 180-220 px) and route arrows between box edges.
- Colour as the only signal: add text or shapes so it survives greyscale.
- A `chart` block with series of different lengths or strings in `values`
  falls back to plain code; check lengths match `x`.
- HTML that depends on the parent page's styles or on a library from a CDN
  renders blank in the sandbox.

## Verification

- The one-sentence idea from step 1 can be read off the picture alone.
- The block uses a supported fence (`svg`, `html` or `chart`) and the JSON of
  a `chart` block parses with matching lengths.
- No `http://` or `https://` resource is referenced inside the block.
- Every number shown comes from a source in the conversation.
