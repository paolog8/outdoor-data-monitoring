# Excel-like tables in the dashboard

Scientists keep cell lists in Excel or LibreOffice. Every dashboard task that needs more
than one cell currently means exporting a CSV, editing it and importing it again, or filling
one form per cell. This note lists where a spreadsheet-like table would remove that round
trip, in the order worth doing.

"Excel-like" here means, concretely: paste a block copied from a spreadsheet into a grid,
edit cells in place, fill a value down a column, sort and filter what is shown, and copy the
table back out. It does not mean formulas, arbitrary SQL or attachments in cells.

## 1. Register new cells (Registry → Cells)

**Today:** a base name plus suffixes for batches, one metadata set for the whole batch, or a
CSV upload for per-cell metadata with all-or-nothing validation.

**Problem:** a typical batch has per-cell differences (position, area, structure) that the
suffix form cannot express, so it goes through the CSV import. Exporting a template, keeping
the columns right and re-uploading is the slowest part of entering new cells.

**Excel-like:** one editable grid per batch, seeded with one row per name; paste the rows
from the spreadsheet; set the shared columns (owner, group, cell type, experiment) once with
fill-down; validate and insert as today. The existing CSV import stays as the fallback for
large files.

This is the best first change: it is where the CSV round trip hurts most and it reuses the
validation and insert code that already exists.

## 2. Edit existing cells (Registry → Cells)

**Today:** one form per cell ("Edit existing cell"), saved one cell at a time.

**Problem:** setting the same owner, group or published flag on six pixels of one substrate
means six select-edit-submit cycles. Changing metadata after a re-measurement is a common
task.

**Excel-like:** the "All cells" table (already shown, now including `published`) becomes
editable in place for the registry columns, or gets a multi-select plus "apply to selected".
The per-cell form stays for the long text fields (structure, NOMAD link).

## 3. Setup events (Events → Setup)

**Today:** already a `st.data_editor` grid with one row per cell and per-row metadata, plus
sensor presets and board/channel columns. This is the closest to Excel in the app.

**Missing:** pasting a block of cell names and dates from a spreadsheet, and duplicating a
row for the sibling pixels of the same substrate. Both are small additions on top of the
existing grid; check what the installed Streamlit version supports for paste first.

## 4. Read-only registry tables (scientists, groups, experiments, sensors)

**Today:** `st.dataframe` tables, no editing; changes go through a small form.

**Problem:** low volume, so the form is usually fine. Inline edit would help for affiliations
and group notes, but this is the least valuable of the four.

## What not to build

- Formulas or computed columns: PCE and coverage are computed in the database and Grafana.
- Editing measurement or event rows in bulk: the event log is append-only by design, with the
  Corrections tab for the most recent event per slot.
- Uploading spreadsheets as a data source: the CSV import covers the one-off case.

## Recommendation

Start with **1 (register new cells)**: paste into a per-batch grid with fill-down, reusing the
existing validation. It removes the most common CSV round trip and does not change the
database or the ingestion path. A small follow-up that fits the same pattern is making the
`published` column editable in the "All cells" table for several selected cells at once.
