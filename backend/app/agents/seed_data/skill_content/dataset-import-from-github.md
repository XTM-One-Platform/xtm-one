# Import an evaluation dataset from GitHub

A person points you at a GitHub repository holding annotated data and wants to evaluate agents on it. You read the repository, tell them what it holds and how it maps onto a dataset, write the conversion, check it, and import it once they agree. The tools: `inspect_github_repository`, `read_github_file`, `preview_github_dataset_conversion`, `import_github_dataset` (administrators only).

## 1. Read the repository

- `inspect_github_repository(repository)`: keep the `commit` it returns and name it in every later call, so what you read is what you import. Narrow a large repository with `path_prefix`.
- `read_github_file` the README first, then a sample of each kind of file the data lives in: the texts, and the annotations if they are apart (a LabelStudio or doccano export, BRAT `.ann`, CoNLL, JSONL, CSV). Read enough to know the exact fields, the label set and how annotations point at the text (character offsets, token indexes, ids).
- Look for the license. `license: null` means the repository states none: the data is then not free to redistribute, whatever its README implies.

## 2. Explain before converting

Tell the person, briefly, before writing code:

- What one record is (a report, a passage, a question) and how many there are.
- The dataset family it fits: `STIX_BUNDLE` (entities and relationships to extract as a STIX 2.1 bundle), `CLASSIFICATION` (labels from a fixed set: declare it as `label_vocabulary`), `STRUCTURED_JSON` (an answer of a known shape: declare it as `output_schema`), `PROSE` (free text a judge reads).
- What an entry's `input_prompt` and `expected_answer` will be, and whether the source text is attached as a file.
- Every transformation the source needs: labels mapped to the family's types, mentions merged into one object, relations turned the other way, records or labels left out and why.
- The license, and what it allows.

Ask when a choice is theirs: which split, which labels to keep, a family the data could fit two ways.

## 3. Write the conversion

The script is Python, run in the sandbox without network, after a prelude that gives:

- `list_files(prefix="")`, `read_text(path)`, `read_json(path)`, `read_bytes(path)`: the files you name in `paths`, by their repository paths.
- `write_dataset(entries, **dataset)`: hands the dataset back. Call it once, at the end.

An entry: `input_prompt`, `expected_answer` (a dict or a list is stored as its JSON: a STIX bundle can be built as a dict), `description` (what the entry is: its source file or record id), `evaluation_prompt` (what the judge checks for this entry, when it differs from the dataset's instructions), `output_schema`, `files` (a path you read, attached as is, or `{"filename", "content"}` for a text you make). The dataset: `name`, `description`, `evaluation_instructions`, `family`, `label_vocabulary`, `output_schema`.

Keep the order of the source, keep ids stable, and print counts (records read, kept, left out by reason): the preview shows the output.

Write into the dataset's `description`, in English, where the data comes from (repository, paper, link), its license (or that it states none: internal evaluation only, not to redistribute), and every transformation of step 2 with the counts the script computed. A reader of the dataset must know how it departs from the published annotations without reading the script.

## 4. Preview until the import accepts it

`preview_github_dataset_conversion` runs the script and checks the dataset exactly as the import will. Read `error` (the traceback), `warnings` and `validation_error` (what the import refuses: an unknown family, a label outside the vocabulary, an expected answer that is not a STIX bundle or does not match the schema), fix the script, and preview again until both are null, at most 6 previews: past that, show the person the remaining error and ask how to go on. Then read the first entries: do they say what the source says?

## 5. Import

Show the person the entry count, a sample entry and the description, and import only once they agree: `import_github_dataset` with the same repository, commit, paths and script. The dataset records where it came from. Give them its name and id; an evaluation can then link it.
