# GTA VC Python Converter

Converts GTA Vice City assets from a single `model.zip` archive into:

- **Models/WDR/** — `.glb` files (one per `.wdr`)
- **Textures/WTD/archive_XXX/** — `.png` files (one per texture inside each `.wtd`)
- **Unsupported/WBS, WFT/** — original `.wbs` / `.wft` files (preserved, not deleted)
- **Original_Inventory/** — flat lists of all original files
- **Reports/** — `REPORT.json`, `REPORT.txt`, `conversion_summary.txt`
- **Models/Failed/** and **Textures/Failed/** — JSON + TXT lists of failures

## Output

The script produces exactly one file:
