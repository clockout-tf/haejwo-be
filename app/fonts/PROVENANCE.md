# PDF font provenance

The bundled regular and bold files are static Google Noto Sans KR fonts used by
all Backend PDF renderers. The source is `notofonts/noto-cjk` revision
`4efc2774c63917927efe769ca845def6bd6debae` and is distributed under the SIL Open
Font License 1.1 in `OFL.txt`.

The source variable font SHA-256 is
`194018e6b2b293a7964f037b25c0249ce1418bc9ab3c971060a03aa57861e252`. Static
Regular and Bold files were produced with fonttools 4.68.0 using
`updateFontNames=True` for ReportLab TTF embedding.

| File | SHA-256 |
| --- | --- |
| `NotoSansKR-Regular.ttf` | `b0ff3c9179a17e8a3c1fde575586d75395f9eab6f5852d047454777c95f5fbfb` |
| `NotoSansKR-Bold.ttf` | `255d4c4c29c26c78badd985a725a96e706d089ff5cd0e7809f464f9d73acb86a` |
| `OFL.txt` | `1c05c68c34f9708415aada51f17e1b0092d2cea709bf4a94cd38114f9e73d7d9` |

Both static files contain 23,174 cmap entries and the full Hangul syllable
range U+AC00–U+D7A3. ReportLab embeds the fonts in generated PDFs.
