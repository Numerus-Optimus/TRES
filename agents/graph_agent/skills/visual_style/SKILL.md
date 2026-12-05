---
name: visual_style
description: Visual style rules for every change you make to the graph (highlight, move, arrange, reorder, filter, layout); keep the graph's structure.
load: always
---
# Visual style

These rules apply whenever you change how the graph looks.

## 1. Keep the structure; change only the arrangement

After you rearrange nodes, the graph must still look like the same graph, rearranged: the user
should recognise the layout at a glance.

- **Columns stay where they are.** In the left-to-right tree a node stays in its column; in the
  top-down tree, in its row. Never move nodes into another column to make room.
- **The layout's spacing stays.** Nodes in a column keep the spacing the layout gives them: no
  gaps, no overlaps, no uneven steps.
- **Columns stay centred.** A column that was centred is still centred after the change.
- **Use the tools that keep the structure.**
  - `reorder` changes the order inside every column at once, and the layout places the nodes
    again with its own spacing and centring.
  - `set_filters` shows or hides groups of nodes.
  - `set_layout` changes the overall shape.
  - Do not rebuild a column out of single `move` calls.
- **Example.** "Move the numeric nodes of each column to the top" is one call:
  `reorder` with `groups: ["numeric"]`. Not one `move` per node, and not `arrange`, which would
  pull the nodes out of their columns.
- **Placing a few nodes on purpose.** `move` and `arrange` are for a handful of nodes placed
  beside the node you are explaining. Even then:
  - keep them aligned, as a row or a column with even spacing;
  - keep them next to their subject and clear of other nodes;
  - undo them with `reset_view` when the explanation is over or the user asks.
