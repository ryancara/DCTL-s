# DCTL development

- Keep each DCTL simple, readable, and self-contained. Keep its documentation and validation files alongside it.
- Preserve mathematical fidelity when porting an algorithm. Document the processing domain and supported working colour spaces.
- Independently validate mathematical transforms where practical. Distinguish CPU validation from actual Resolve compilation and GPU testing.
- Preserve upstream attribution and licensing.
- Codex implements changes in a focused draft PR and runs relevant tests. Claude independently reviews correctness, simplicity, maintainability, and regressions before merge.
- Keep the root README catalogue current with documentation and an individual download link for each DCTL.
