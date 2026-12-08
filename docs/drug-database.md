# Drug Database

MedLog needs a drug database to power the medication search during interviews. The database is loaded into MedLog's own SQL store and queried locally — no external service is called at interview time.

> [!IMPORTANT]
> MedLog does **not** include a licensed drug database. You must either supply your own (see below) or use the built-in dummy dataset for development and demo purposes.

> [!WARNING]
> Choose `DRUG_IMPORTER_PLUGIN` before the first start. Switching it on a database that already holds drug data is **not supported**: drug definitions of different importers collide, and recorded intakes reference drugs of the previous importer.
> If MedLog detects a switch, it refuses to start and logs which plugin the database was set up with. Either set `DRUG_IMPORTER_PLUGIN` back to that value, or wipe the database to start over with the new plugin. Wiping deletes **all** MedLog data, including studies, interviews and intakes.

---

## Built-in Dummy Dataset

MedLog ships with a small dummy drug dataset that is used automatically when no real drug data source is configured. It contains a handful of made-up entries just enough to demonstrate the search and intake workflow.

To use it, set:

```
DRUG_IMPORTER_PLUGIN=DummyDrugImporterV1
```

This is the default value. No further configuration is needed.

> [!NOTE]
> The dummy dataset is not useful for real clinical data collection. It is only intended for demos, development, and automated tests.

---

## MMI Pharmindex (GKV Arzneimittelindex)

MedLog ships with a production-ready importer for the **MMI Pharmindex** (`GKV Arzneimittelindex`), a licensed German drug reference database published by MMI (Medi-Media Informations-GmbH).

> [!IMPORTANT]
> The MMI Pharmindex is a **licensed, proprietary database**. You must have a valid subscription with MMI to use it. MedLog does not include the data files and cannot help you obtain a license.
> Contact: [https://www.mmi.de](https://www.mmi.de)

To enable it:

```
DRUG_IMPORTER_PLUGIN=MMIPharmindex1_32
```

### Loading data manually

Upload a dataset via the admin section of the web UI, or trigger the import via the REST API endpoint `PUT /drug/db/update` (requires `DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB=true`).

### Automatic FTP updates

When MMI provides access via FTP, MedLog can poll for new dataset versions and import them automatically:

```
DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=true
DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB=true
DRUG_IMPORTER_SOURCE_FTP_HOST=ftp.mmi.de
DRUG_IMPORTER_SOURCE_FTP_USER=<your-ftp-user>
DRUG_IMPORTER_SOURCE_FTP_PASSWORD=<your-ftp-password>
DRUG_IMPORTER_SOURCE_FTP_PORT=21
```

With automatic updates on, the background worker checks the FTP server for a new release at its start and then every 24 hours. When it finds one, it downloads and imports it. `DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC` (default: 3600 s) does not set this interval: it only limits how often MedLog asks the FTP server. Within that time MedLog reuses the last answer, for example for the update status in the admin area.

### Update window

Imports are long and use a lot of memory. To keep them out of working hours, or to give instances that share a VM different windows, restrict the automatic update to some hours of the day:

```
DRUG_DATA_IMPORT_ALLOWED_HOURS=[2,3,4,5]
```

With this setting:

- The check for a new release, its download and its import all run only within these hours. The worker no longer checks at its start, but at the start (minute 0) of each listed hour.
- The hours are UTC all year. In local time the window moves by one hour with daylight saving time: 02:00 UTC is 03:00 in Germany in winter and 04:00 in summer.
- A window may cross midnight, for example `[22,23,0,1]`.
- List at least two hours, so that the download and the import fit into one window.
- An update started by an administrator (`PUT /drug/db/update`), the first import of an instance without drug data and a rebuild of the drug search index start right away, also outside the window. This includes a release that is already downloaded and waits for the window, for example a release queued again after a restart: `PUT /drug/db/update` starts its import right away.
- An empty list or hours outside 0 to 23 stop MedLog at its start with an error message.

Without the setting, the worker checks at its start and then every 24 hours, and imports start at any time.

### Failed and interrupted imports

While a new release is being imported, the search, the drug lists and the update status keep using the previous complete release. A release only becomes active once its import has finished.

If an import fails, or is interrupted (for example because the worker or its container was restarted), MedLog cleans up after it:

- At its next start the worker marks an import that is still marked as running as failed.
- The drug data of the failed import is removed. Drugs that recorded intakes refer to are kept, so the intakes stay complete.
- The drug search index is rebuilt from the active release if it does not match it. The rebuild runs before the release is imported again. Until the rebuild is done, the search answers that the index is not ready yet (HTTP 425).
- The release is imported again at the next start of the worker or the next automatic update run, within `DRUG_DATA_IMPORT_ALLOWED_HOURS` if that is set. MedLog uses the downloaded files when they are still complete, and downloads the release again otherwise (this needs `DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=true`).
- After `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS` attempts (default: 3) MedLog gives up on the release. It is skipped until a newer release is published or an administrator starts the update by hand with `PUT /drug/db/update`, which ignores the limit. A downloaded archive that can not be unpacked (it is damaged on the server) counts as an attempt too, so a broken release is not downloaded again and again.

The update status (`GET /drug/db/update`) shows the error of the last failed or interrupted import. It reports an update as running only while a release is downloaded or imported. A release that waits for `DRUG_DATA_IMPORT_ALLOWED_HOURS` does not count as running.

> [!IMPORTANT]
> Run exactly one background worker per MedLog instance. A second worker would treat an import that is still running as interrupted. See [Separate background worker](production.md#separate-background-worker-optional).

### Downloaded files

Downloads are stored in `DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR`, one archive (`<release>.zip`) and its unpacked directory per release. Use a persistent path, so a restart does not download a release again. The first download creates the directory, parent directories included. If it can not be created or written to, the download fails and the update status shows why. An archive that was downloaded earlier and is complete is reused.

MedLog deletes old releases in this directory before and after each download and after each successful import, and keeps the newest `DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS` (default: 2; `null` keeps all). It never deletes:

- releases that wait for their import, are being imported or wait for a retry of a failed import,
- `DRUG_TABLE_PROVISIONING_SOURCE_DIR`,
- files and directories in the storage directory that MedLog did not download.

Because of this cleanup, every MedLog instance needs a storage directory of its own.

Downloads and unpacking first write to temporary names (`.part`, `.extracting`), so an interrupted download never leaves a file that looks complete. Archives that older MedLog versions saved as `<release>.zip.zip` are renamed to `<release>.zip` when that release is downloaded again, or deleted together with their release by the cleanup.

### Memory tuning

The import is a bulk operation. On low-memory machines, reduce the batch size:

```
DRUG_IMPORTER_BATCH_SIZE=50000   # default is 200000
```

### Active substances

The MMI importer adds two fields with the active substances of each drug:

- **Wirkstoffe** (`wirkstoffe`): the active substances. Salts, esters and similar forms show their base substance in brackets, for example `Metformin hydrochlorid (Metformin)`. The field is searchable, and it can also be filled in for drugs that are not in the drug database.
- **Wirkstärke** (`wirkstaerke`): the amount of each active substance, with its reference quantity where MMI states one, for example `Dulaglutid 1,5 mg / 0,5 ml` (per pen) or `Insulin glargin 1000 E. / 10 ml`. A substance without a stated amount is listed by name only. Drugs where no substance has an amount, which is common for herbal products, have no Wirkstärke. This field is not searchable.

Both fields are shown in the search results, before "Menge", and are exported like the other drug attributes.

Only active ingredients are imported (MMI molecule type A). Excipients and other kinds of constituents are left out and are not searchable. For current products the substances come from the composition of their items. Archived products without item data take them from `ARCHIVE_PRODUCTMOLECULE.CSV`.

The search matches a substance from the start of a word: `Estradiol` finds drugs with Estradiol, but not Ethinylestradiol. Drugs found only through a substance are listed after the drugs found through their name, codes or other searchable fields, and are marked "Treffer über Wirkstoff" in the hit list. Drugs entered by users (not in the drug database) still come last.

The import reads four files in addition to the ones it read before: `ITEM_COMPOSITIONELEMENT.CSV`, `COMPOSITIONELEMENT.CSV`, `MOLECULE.CSV` and `ARCHIVE_PRODUCTMOLECULE.CSV`. They are part of the regular MMI Pharmindex release. A release directory without them counts as incomplete.

> [!NOTE]
> The substance data arrives with the next MMI release that is imported after the upgrade. Until then the Wirkstoffe and Wirkstärke rows in the hit list stay empty, the search finds no drugs through their substances, and the Wirkstoffe field for drugs that are not in the drug database offers no choices. Intakes recorded on drugs of earlier releases keep empty substance fields, so exports of studies that span the upgrade have substance data only for intakes on drugs of the newly imported release.

---

## Writing Your Own Drug Importer Plugin

If you use a different drug database (national formulary, in-house drug catalogue, etc.) you can implement a custom importer plugin.

Plugins live in:

```
MedLog/backend/medlogserver/model/drug_data/
```

The two built-in plugins (`DummyDrugImporterV1`, `MMIPharmindex1_32`) serve as reference implementations. A plugin must:

1. Implement the base importer interface defined in that package.
2. Be registered in `DRUG_IMPORTER_PLUGIN` literal type in [config.py](../MedLog/backend/medlogserver/config.py).

There is no formal plugin API documentation yet. Reading the dummy importer source is the recommended starting point.

If your data has active substances, the importer can make them searchable in their own ranking tier. List the field names in the class variable `active_substance_field_names` of your importer (a tuple, empty by default; the MMI importer sets `("wirkstoffe",)`). Each listed field must be a searchable `attrs_multi_ref` field; other names are ignored with a warning in the log. The search index stores the display texts of these fields' list of values items in a separate column and matches search words there from the start of a word. Drugs found only through these fields are ranked after the drugs found through their name, codes or other searchable fields (user entered drugs still come last), and the search result marks them with `matched_via_substance`. Without the class variable, a searchable multi reference field is searched like any other field.

> [!NOTE]
> If you build an importer for a publicly redistributable drug dataset, consider contributing it back to the project via a pull request.
