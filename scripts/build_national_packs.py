import csv
import json
import math
import os
import re
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from openpyxl import load_workbook

from manifest_utils import (
    build_file_entry,
    build_standard_manifest,
    utc_now_iso,
)


OUTPUT_ROOT = "countries"
USER_AGENT = "MostoFitNationalPackBuilder/1.0"
DE_BLS_SOURCE = "national_sources/DE/BLS_4_0_Daten_2025_DE.xlsx"

CIQUAL_DATASET_DOI = "doi:10.57745/RDMHWY"
CIQUAL_API_BASE = "https://entrepot.recherche.data.gouv.fr/api"
MAX_RETRIES = 5
REQUEST_TIMEOUT_SECONDS = 60
DOWNLOAD_TIMEOUT_SECONDS = 180
RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}

CANADA_CNF_RESOURCE_ID = "019f2a90-e3a9-489d-b6e1-f74f4ba1d006"
OPEN_CANADA_API_BASE = "https://open.canada.ca/data/api/action"

GB_COFID_SOURCE = "national_sources/GB/McCance_Widdowsons_Composition_of_Foods_Integrated_Dataset_2021.xlsx"
# ============================================================
# Shared helpers
# ============================================================

def normalize_text(value):
    return re.sub(r"\s+", " ", str(value or "").strip())


def normalize_for_match(value):
    text = normalize_text(value).lower()
    text = unicodedata.normalize("NFKD", text)
    return "".join(char for char in text if not unicodedata.combining(char))


def normalize_key(item):
    return normalize_text(item.get("name")).lower()


def to_float(value):
    if value in (None, ""):
        return None

    text = str(value).strip().replace(",", ".")
    text = re.sub(r"[^\d.\-]", "", text)

    if not text:
        return None

    try:
        return float(text)
    except ValueError:
        return None


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def retry_delay(attempt, response_headers=None):
    if response_headers:
        retry_after = response_headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except (TypeError, ValueError):
                try:
                    from email.utils import parsedate_to_datetime
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    return max(
                        0.0,
                        (retry_at - datetime.now(timezone.utc)).total_seconds(),
                    )
                except (TypeError, ValueError, OverflowError):
                    pass
    return min(30.0, 1.0 * (2 ** attempt))


def http_status(error):
    if isinstance(error, HTTPError):
        return error.code
    return None


def should_retry(error):
    status = http_status(error)
    if status is not None:
        return status in RETRYABLE_HTTP_STATUSES
    return isinstance(error, (URLError, TimeoutError))


def fetch_json(url):
    last_error = None
    for attempt in range(MAX_RETRIES):
        request = Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise RuntimeError(f"Expected a JSON object from {url}")
            return payload
        except Exception as error:
            last_error = error
            if not should_retry(error) or attempt == MAX_RETRIES - 1:
                raise
            headers = getattr(error, "headers", None)
            delay = retry_delay(attempt, headers)
            print(
                f"Temporary request failure for {url}; retrying in "
                f"{delay:.1f}s (attempt {attempt + 1}/{MAX_RETRIES})",
                flush=True,
            )
            time.sleep(delay)
    raise last_error


def download_file(url, output_path):
    last_error = None
    for attempt in range(MAX_RETRIES):
        request = Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                with open(output_path, "wb") as f:
                    f.write(response.read())
            return
        except Exception as error:
            last_error = error
            if not should_retry(error) or attempt == MAX_RETRIES - 1:
                raise
            headers = getattr(error, "headers", None)
            delay = retry_delay(attempt, headers)
            print(
                f"Temporary download failure for {url}; retrying in "
                f"{delay:.1f}s (attempt {attempt + 1}/{MAX_RETRIES})",
                flush=True,
            )
            time.sleep(delay)
    raise last_error
    
def find_header(headers, starts_with):
    for header in headers:
        text = normalize_text(header)
        if text.startswith(starts_with):
            return header
    return None

def make_pack_item(
    name,
    brand,
    calories,
    protein,
    carbs,
    fat,
    source,
    source_item_id=None,
):
    item = {
        "name": normalize_text(name),
        "brand": brand,
        "barcode": None,
        "calories": round(calories, 2),
        "protein": round(protein, 2),
        "carbs": round(carbs, 2),
        "fat": round(fat, 2),
        "servingSize": 100.0,
        "servingUnit": "g",
        "isLiquid": False,
        "source": source,
    }

    normalized_source_item_id = normalize_text(source_item_id)

    if normalized_source_item_id:
        item["sourceItemId"] = normalized_source_item_id

    return item

def add_unique_item(items, seen, item):
    key = normalize_key(item)
    if key in seen:
        return

    seen.add(key)
    items.append(item)


def is_empty_macro_row(calories, protein, carbs, fat):
    return calories == 0.0 and protein == 0.0 and carbs == 0.0 and fat == 0.0


def validate_national_items(country, items):
    if not items:
        raise RuntimeError(f"{country}: generated pack is empty")

    for item in items:
        if not normalize_text(item.get("name")):
            raise RuntimeError(f"{country}: generated pack contains an item with no name")
        for field in ("calories", "protein", "carbs", "fat"):
            value = item.get(field)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or value < 0
            ):
                raise RuntimeError(
                    f"{country}: generated pack contains invalid {field} for "
                    f"'{item.get('name')}'"
                )

    existing_path = os.path.join(OUTPUT_ROOT, country, "national.json")
    if os.path.exists(existing_path):
        try:
            with open(existing_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, list) and existing:
                minimum = max(1, len(existing) * 0.5)
                if len(items) < minimum:
                    raise RuntimeError(
                        f"{country}: generated pack has {len(items)} items, less than "
                        f"50% of existing valid pack ({len(existing)} items)"
                    )
        except (OSError, json.JSONDecodeError):
            # Corrupt existing data must not block a valid newly generated pack.
            pass


def write_national_pack(country, items, manifest):
    validate_national_items(country, items)

    country_dir = os.path.join(OUTPUT_ROOT, country)
    os.makedirs(country_dir, exist_ok=True)
    national_path = os.path.join(country_dir, "national.json")
    manifest_path = os.path.join(country_dir, "national_manifest.json")

    national_fd, national_tmp = tempfile.mkstemp(
        prefix=f"{country}_national_", suffix=".json", dir=country_dir
    )
    manifest_fd, manifest_tmp = tempfile.mkstemp(
        prefix=f"{country}_manifest_", suffix=".json", dir=country_dir
    )
    os.close(national_fd)
    os.close(manifest_fd)

    try:
        with open(national_tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        with open(manifest_tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        os.replace(national_tmp, national_path)
        os.replace(manifest_tmp, manifest_path)
    finally:
        for temp_path in (national_tmp, manifest_tmp):
            if os.path.exists(temp_path):
                os.remove(temp_path)

# ============================================================
# Germany — BLS 4.0
# ============================================================

def build_germany_bls():
    if not os.path.exists(DE_BLS_SOURCE):
        raise FileNotFoundError(f"Missing BLS source file: {DE_BLS_SOURCE}")

    workbook = load_workbook(DE_BLS_SOURCE, read_only=True, data_only=True)
    sheet = workbook.active

    rows = sheet.iter_rows(values_only=True)
    headers = list(next(rows))
    header_set = set(headers)

    required_headers = {
        "BLS Code",
        "Lebensmittelbezeichnung",
        "Food name",
    }

    missing = required_headers - header_set
    if missing:
        raise RuntimeError(f"Missing required BLS headers: {missing}")

    kcal_header = find_header(headers, "ENERCC Energie (Kilokalorien)")
    protein_header = find_header(headers, "PROT625 Protein")
    fat_header = find_header(headers, "FAT Fett")
    carbs_header = find_header(headers, "CHO Kohlenhydrate, verfügbar")

    if not kcal_header or not protein_header or not fat_header or not carbs_header:
        raise RuntimeError(
            "Could not find required BLS nutrient columns. "
            f"kcal={kcal_header}, protein={protein_header}, fat={fat_header}, carbs={carbs_header}"
        )

    index = {header: i for i, header in enumerate(headers)}

    items = []
    seen = set()

    for row in rows:
        code = row[index["BLS Code"]]
        name_de = row[index["Lebensmittelbezeichnung"]]
        name_en = row[index["Food name"]]

        if not code or not name_de:
            continue

        calories = to_float(row[index[kcal_header]]) or 0.0
        protein = to_float(row[index[protein_header]]) or 0.0
        fat = to_float(row[index[fat_header]]) or 0.0
        carbs = to_float(row[index[carbs_header]]) or 0.0

        if is_empty_macro_row(calories, protein, carbs, fat):
            continue

        name = normalize_text(name_de)
        english_name = normalize_text(name_en)

        final_name = name
        if english_name and english_name.lower() != name.lower():
            final_name = f"{name} / {english_name}"

        item = make_pack_item(
            name=final_name,
            brand=None,
            calories=calories,
            protein=protein,
            carbs=carbs,
            fat=fat,
            source="germany_bls",
            source_item_id=code,
        )

        add_unique_item(items, seen, item)

    items.sort(key=lambda item: item["name"].lower())

    national_path = os.path.join(OUTPUT_ROOT, "DE", "national.json")
    national_relative_path = "countries/DE/national.json"
    country_dir = os.path.dirname(national_path)
    os.makedirs(country_dir, exist_ok=True)
    temp_fd, temp_path = tempfile.mkstemp(
        prefix="DE_national_manifest_", suffix=".json", dir=country_dir
    )
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)

        file_entry = build_file_entry(
            file_path=temp_path,
            relative_path=national_relative_path,
            kind="national",
            record_count=len(items),
        )

        manifest = build_standard_manifest(
            pack_id="bls_de_4_0",
            pack_type="national",
            country_iso2="DE",
            source="germany_bls",
            source_name=(
                "Bundeslebensmittelschlüssel (BLS), Version 4.0 "
                "- Deutsche Nährstoffdatenbank"
            ),
            publisher="Max Rubner-Institut",
            dataset_version="4.0",
            license_id="CC-BY-4.0",
            source_url="https://blsdb.de/download",
            license_url="https://creativecommons.org/licenses/by/4.0/",
            modified=True,
            modifications=[
                "selected energy, protein, carbohydrate and fat fields",
                "combined German and English food names where available",
                "normalized text and nutrient values to the MostoFit food schema",
                "removed records with no energy or macronutrient values",
                "deduplicated records by normalized food name",
                "sorted records by food name",
                "converted the source XLSX workbook to JSON",
            ],
            generated_at=utc_now_iso(),
            record_count=len(items),
            files=[file_entry],
            extra_fields={
                "owner": "Max Rubner-Institut",
                "itemCount": len(items),
                "file": national_relative_path,
                "sourceFile": DE_BLS_SOURCE,
                "doi": "10.25826/Data20251217-134202-0",
                "attribution": (
                    "Max Rubner-Institut (2025): "
                    "Bundeslebensmittelschlüssel (BLS), Version 4.0 "
                    "- Deutsche Nährstoffdatenbank. Karlsruhe."
                ),
            },
        )

        write_national_pack("DE", items, manifest)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    print(f"Saved Germany BLS national pack: {len(items)} items")
    return len(items)


# ============================================================
# France — CIQUAL
# ============================================================

def get_ciqual_dataset_files():
    encoded_doi = quote(CIQUAL_DATASET_DOI, safe=":")
    url = (
        f"{CIQUAL_API_BASE}/datasets/export"
        f"?exporter=dataverse_json&persistentId={encoded_doi}"
    )

    payload = fetch_json(url)
    return payload.get("datasetVersion", {}).get("files", [])


def find_ciqual_file(files, starts_with, ends_with=".xml"):
    matches = []

    for file_entry in files:
        data_file = file_entry.get("dataFile", {})
        filename = data_file.get("filename", "")
        persistent_id = data_file.get("persistentId", "")
        filename_l = filename.lower()

        if not persistent_id:
            continue

        if not filename_l.endswith(ends_with):
            continue

        if starts_with == "alim_":
            if filename_l.startswith("alim_") and not filename_l.startswith("alim_grp_"):
                matches.append({
                    "filename": filename,
                    "persistentId": persistent_id,
                })
            continue

        if filename_l.startswith(starts_with):
            matches.append({
                "filename": filename,
                "persistentId": persistent_id,
            })

    if not matches:
        available = [
            file_entry.get("dataFile", {}).get("filename", "")
            for file_entry in files
        ]
        raise RuntimeError(
            f"Could not find CIQUAL file starting with '{starts_with}'. "
            f"Available files: {available}"
        )

    matches.sort(key=lambda item: item["filename"])

    if starts_with == "alim_":
        for item in matches:
            basename = os.path.basename(item["filename"]).lower()
            if basename.startswith("alim_") and not basename.startswith("alim_grp_"):
                return item

    return matches[-1]


def download_ciqual_xml_files():
    files = get_ciqual_dataset_files()
    temp_dir = tempfile.mkdtemp(prefix="ciqual_")

    wanted = {
        "alim": find_ciqual_file(files, "alim_"),
        "const": find_ciqual_file(files, "const_"),
        "compo": find_ciqual_file(files, "compo_"),
    }

    downloaded = {}

    for key, file_info in wanted.items():
        encoded_file_doi = quote(file_info["persistentId"], safe=":")
        download_url = (
            f"{CIQUAL_API_BASE}/access/datafile/:persistentId"
            f"?persistentId={encoded_file_doi}"
        )

        output_path = os.path.join(temp_dir, file_info["filename"])

        print(f"Downloading CIQUAL {key} file: {file_info['filename']}")
        download_file(download_url, output_path)

        downloaded[key] = {
            "path": output_path,
            "filename": file_info["filename"],
            "persistentId": file_info["persistentId"],
        }

    return downloaded


def xml_text(parent, tag_name):
    child = parent.find(tag_name)
    if child is None or child.text is None:
        return ""
    return normalize_text(child.text)


def parse_ciqual_alim(path):
    foods = {}

    root = ET.parse(path).getroot()

    for alim in root.findall("ALIM"):
        code = xml_text(alim, "alim_code")
        name_fr = xml_text(alim, "alim_nom_fr")
        name_en = xml_text(alim, "alim_nom_eng")

        if not code or not name_fr:
            continue

        final_name = name_fr
        if name_en and name_en.lower() != name_fr.lower():
            final_name = f"{name_fr} / {name_en}"

        foods[code] = final_name

    return foods


def parse_ciqual_const(path):
    nutrients = {}

    root = ET.parse(path).getroot()

    for const in root.findall("CONST"):
        code = xml_text(const, "const_code")
        name_fr = xml_text(const, "const_nom_fr")
        name_en = xml_text(const, "const_nom_eng")
        infoods = xml_text(const, "code_INFOODS")

        if code:
            nutrients[code] = {
                "name_fr": name_fr,
                "name_en": name_en,
                "infoods": infoods,
            }

    return nutrients


def identify_ciqual_macro_codes(nutrients):
    kcal_code = None
    protein_code = None
    fat_code = None
    carbs_code = None

    for code, meta in nutrients.items():
        infoods = normalize_for_match(meta.get("infoods", ""))
        name = normalize_for_match(
            " ".join([
                meta.get("name_fr", ""),
                meta.get("name_en", ""),
                meta.get("infoods", ""),
            ])
        )

        if not kcal_code and "kcal" in name:
            kcal_code = code

        if not protein_code and (
            "proteines" in name or "protein" in name or infoods == "prot"
        ):
            protein_code = code

        if not fat_code and (
            "lipides" in name or "fat" in name or infoods == "fat"
        ):
            fat_code = code

        if not carbs_code and (
            "glucides" in name
            or "carbohydrate" in name
            or infoods in {"choavl", "chocdf"}
        ):
            carbs_code = code

    if not kcal_code or not protein_code or not fat_code or not carbs_code:
        raise RuntimeError(
            "Could not identify CIQUAL macro codes. "
            f"kcal={kcal_code}, protein={protein_code}, fat={fat_code}, carbs={carbs_code}"
        )

    print(
        "CIQUAL macro codes: "
        f"kcal={kcal_code}, protein={protein_code}, fat={fat_code}, carbs={carbs_code}"
    )

    return {
        "calories": kcal_code,
        "protein": protein_code,
        "fat": fat_code,
        "carbs": carbs_code,
    }


def parse_ciqual_compo(path, macro_codes):
    wanted_codes = set(macro_codes.values())
    reverse_codes = {value: key for key, value in macro_codes.items()}

    values_by_food = {}

    root = ET.parse(path).getroot()

    parsed_records = 0
    parsed_macro_values = 0

    for compo in root.findall("COMPO"):
        food_code = xml_text(compo, "alim_code")
        nutrient_code = xml_text(compo, "const_code")
        raw_value = xml_text(compo, "teneur")

        if not food_code or not nutrient_code:
            continue

        parsed_records += 1

        if nutrient_code not in wanted_codes:
            continue

        value = to_float(raw_value)
        if value is None:
            continue

        field = reverse_codes[nutrient_code]
        values_by_food.setdefault(food_code, {})[field] = value
        parsed_macro_values += 1

    print(
        "CIQUAL composition parsed: "
        f"records={parsed_records}, macroValues={parsed_macro_values}, foodsWithMacros={len(values_by_food)}"
    )

    return values_by_food


def build_france_ciqual():
    ciqual_files = download_ciqual_xml_files()

    foods = parse_ciqual_alim(ciqual_files["alim"]["path"])
    nutrients = parse_ciqual_const(ciqual_files["const"]["path"])
    macro_codes = identify_ciqual_macro_codes(nutrients)
    values_by_food = parse_ciqual_compo(ciqual_files["compo"]["path"], macro_codes)

    items = []
    seen = set()

    for food_code, name in foods.items():
        values = values_by_food.get(food_code, {})

        calories = values.get("calories", 0.0)
        protein = values.get("protein", 0.0)
        fat = values.get("fat", 0.0)
        carbs = values.get("carbs", 0.0)

        if is_empty_macro_row(calories, protein, carbs, fat):
            continue

        item = make_pack_item(
            name=name,
            brand="CIQUAL",
            calories=calories,
            protein=protein,
            carbs=carbs,
            fat=fat,
            source="france_ciqual",
        )

        add_unique_item(items, seen, item)

    items.sort(key=lambda item: item["name"].lower())

    manifest = {
        "countryIso2": "FR",
        "source": "france_ciqual",
        "sourceName": "Table de composition nutritionnelle des aliments Ciqual",
        "owner": "ANSES",
        "license": "Etalab Open License 2.0",
        "datasetPersistentId": CIQUAL_DATASET_DOI,
        "sourceFiles": {
            "alim": {
                "filename": ciqual_files["alim"]["filename"],
                "persistentId": ciqual_files["alim"]["persistentId"],
            },
            "const": {
                "filename": ciqual_files["const"]["filename"],
                "persistentId": ciqual_files["const"]["persistentId"],
            },
            "compo": {
                "filename": ciqual_files["compo"]["filename"],
                "persistentId": ciqual_files["compo"]["persistentId"],
            },
        },
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "itemCount": len(items),
        "file": "countries/FR/national.json",
    }
    write_national_pack("FR", items, manifest)

    print(f"Saved France CIQUAL national pack: {len(items)} items")
    return len(items)


# ============================================================
# Canada — CNF 2026
# ============================================================

def download_canada_cnf_zip():
    url = f"{OPEN_CANADA_API_BASE}/resource_show?id={CANADA_CNF_RESOURCE_ID}"
    payload = fetch_json(url)

    result = payload.get("result", {})
    download_url = result.get("url")
    filename = result.get("name") or result.get("title") or "canada_cnf_2026.zip"

    if not download_url:
        raise RuntimeError("Could not find Canada CNF download URL from Open Canada API.")

    temp_dir = tempfile.mkdtemp(prefix="canada_cnf_")
    output_path = os.path.join(temp_dir, "canada_cnf_2026.zip")

    print(f"Downloading Canada CNF ZIP: {filename}")
    download_file(download_url, output_path)

    return output_path, {
        "resourceId": CANADA_CNF_RESOURCE_ID,
        "sourceUrl": download_url,
        "filename": filename,
    }


def find_zip_csv(zip_file, filename):
    target = filename.lower()

    for name in zip_file.namelist():
        if os.path.basename(name).lower() == target:
            return name

    raise RuntimeError(f"Could not find {filename} in ZIP")


def read_csv_from_zip(zip_file, member):
    with zip_file.open(member) as f:
        text = f.read().decode("utf-8-sig", errors="replace").splitlines()
    return list(csv.DictReader(text))


def build_canada_cnf():
    zip_path, source_info = download_canada_cnf_zip()

    with zipfile.ZipFile(zip_path, "r") as zip_file:
        food_rows = read_csv_from_zip(zip_file, find_zip_csv(zip_file, "Food_Name.csv"))
        nutrient_rows = read_csv_from_zip(zip_file, find_zip_csv(zip_file, "Nutrient_Amount.csv"))

    foods = {}

    for row in food_rows:
        code = normalize_text(row.get("Food_Code"))
        name_en = normalize_text(row.get("Food_Description_EN"))
        name_fr = normalize_text(row.get("Food_Description_FR"))

        if not code or not name_en:
            continue

        final_name = name_en
        if name_fr and name_fr.lower() != name_en.lower():
            final_name = f"{name_en} / {name_fr}"

        foods[code] = final_name

    macro_codes = {
        "protein": "203",
        "fat": "204",
        "carbs": "205",
        "calories": "208",
    }

    values_by_food = {}

    for row in nutrient_rows:
        food_code = normalize_text(row.get("Food_Code"))
        nutrient_code = normalize_text(row.get("Nutrient_Code"))

        if not food_code or nutrient_code not in macro_codes.values():
            continue

        value = to_float(row.get("Nutrient_Amount"))
        if value is None:
            continue

        field = next(
            field_name
            for field_name, code in macro_codes.items()
            if code == nutrient_code
        )

        values_by_food.setdefault(food_code, {})[field] = value

    items = []
    seen = set()

    for food_code, name in foods.items():
        values = values_by_food.get(food_code, {})

        calories = values.get("calories", 0.0)
        protein = values.get("protein", 0.0)
        fat = values.get("fat", 0.0)
        carbs = values.get("carbs", 0.0)

        if is_empty_macro_row(calories, protein, carbs, fat):
            continue

        item = make_pack_item(
            name=name,
            brand="CNF 2026",
            calories=calories,
            protein=protein,
            carbs=carbs,
            fat=fat,
            source="canada_cnf",
        )

        add_unique_item(items, seen, item)

    items.sort(key=lambda item: item["name"].lower())

    manifest = {
        "countryIso2": "CA",
        "source": "canada_cnf",
        "sourceName": "Canadian Nutrient File 2026",
        "owner": "Health Canada",
        "license": "Open Government Licence - Canada",
        "resourceId": source_info["resourceId"],
        "sourceUrl": source_info["sourceUrl"],
        "sourceFileName": source_info["filename"],
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "itemCount": len(items),
        "file": "countries/CA/national.json",
    }
    write_national_pack("CA", items, manifest)

    print(f"Saved Canada CNF national pack: {len(items)} items")
    return len(items)


# ============================================================
# United Kingdom — CoFID 2021
# ============================================================

def build_united_kingdom_cofid():
    if not os.path.exists(GB_COFID_SOURCE):
        raise FileNotFoundError(f"Missing CoFID source file: {GB_COFID_SOURCE}")

    workbook = load_workbook(GB_COFID_SOURCE, read_only=True, data_only=True)
    sheet = workbook["1.3 Proximates"]

    rows = sheet.iter_rows(values_only=True)
    headers = list(next(rows))
    index = {header: i for i, header in enumerate(headers)}

    required_headers = {
        "Food Code",
        "Food Name",
        "Protein (g)",
        "Fat (g)",
        "Carbohydrate (g)",
        "Energy (kcal) (kcal)",
    }

    missing = required_headers - set(headers)
    if missing:
        raise RuntimeError(f"Missing required CoFID headers: {missing}")

    items = []
    seen = set()

    next(rows, None)
    next(rows, None)

    for row in rows:
        code = row[index["Food Code"]]
        name = row[index["Food Name"]]

        if not code or not name:
            continue

        calories = to_float(row[index["Energy (kcal) (kcal)"]]) or 0.0
        protein = to_float(row[index["Protein (g)"]]) or 0.0
        fat = to_float(row[index["Fat (g)"]]) or 0.0
        carbs = to_float(row[index["Carbohydrate (g)"]]) or 0.0

        if is_empty_macro_row(calories, protein, carbs, fat):
            continue

        item = make_pack_item(
            name=name,
            brand="CoFID 2021",
            calories=calories,
            protein=protein,
            carbs=carbs,
            fat=fat,
            source="uk_cofid",
        )

        add_unique_item(items, seen, item)

    items.sort(key=lambda item: item["name"].lower())

    manifest = {
        "countryIso2": "GB",
        "source": "uk_cofid",
        "sourceName": "McCance and Widdowson's Composition of Foods Integrated Dataset 2021",
        "owner": "UK Government / Public Health England",
        "license": "Open Government Licence",
        "sourceFile": GB_COFID_SOURCE,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "itemCount": len(items),
        "file": "countries/GB/national.json",
    }
    write_national_pack("GB", items, manifest)

    print(f"Saved UK CoFID national pack: {len(items)} items")
    return len(items)
# ============================================================
# Entry point
# ============================================================

def existing_national_pack(country):
    national_path = os.path.join(OUTPUT_ROOT, country, "national.json")
    if not os.path.exists(national_path):
        return None
    try:
        with open(national_path, "r", encoding="utf-8") as f:
            items = json.load(f)
        if not isinstance(items, list) or not items:
            return None
        for item in items:
            if not isinstance(item, dict) or not normalize_text(item.get("name")):
                return None
            for field in ("calories", "protein", "carbs", "fat"):
                value = item.get(field)
                if (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or not math.isfinite(value)
                    or value < 0
                ):
                    return None
        return len(items)
    except (OSError, json.JSONDecodeError):
        return None


def count_available_national_packs():
    if not os.path.isdir(OUTPUT_ROOT):
        return 0
    return sum(
        1
        for country in os.listdir(OUTPUT_ROOT)
        if os.path.isdir(os.path.join(OUTPUT_ROOT, country))
        and existing_national_pack(country) is not None
    )


def failure_reason(error):
    status = http_status(error)
    reason = str(error).strip() or error.__class__.__name__
    return reason, status


def rebuild_index_if_missing():
    index_path = os.path.join(OUTPUT_ROOT, "index.json")
    payload = None
    if os.path.exists(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError):
            payload = None

    if payload and payload.get("countryCount", 0) > 0 and payload.get("countries"):
        return

    manifests = []
    if os.path.isdir(OUTPUT_ROOT):
        for child in sorted(os.listdir(OUTPUT_ROOT)):
            manifest_path = os.path.join(OUTPUT_ROOT, child, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                if manifest.get("countryIso2"):
                    manifests.append(manifest)
            except (OSError, json.JSONDecodeError):
                continue

    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "countryCount": len(manifests),
        "countries": sorted(manifests, key=lambda x: x["countryIso2"]),
    }
    write_json(index_path, payload)


def update_failures(failures):
    failures_path = os.path.join(OUTPUT_ROOT, "failures.json")
    existing = []
    if os.path.exists(failures_path):
        try:
            with open(failures_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            existing = payload.get("failures", [])
        except (OSError, json.JSONDecodeError):
            existing = []

    national_countries = {"DE", "FR", "CA", "GB"}
    preserved = [
        entry for entry in existing
        if entry.get("countryIso2") not in national_countries
    ]
    merged = preserved + failures
    write_json(failures_path, {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "failureCount": len(merged),
        "failures": merged,
    })


def main():
    builders = [
        ("DE", "germany_bls", build_germany_bls),
        ("FR", "france_ciqual", build_france_ciqual),
        ("CA", "canada_cnf", build_canada_cnf),
        ("GB", "uk_cofid", build_united_kingdom_cofid),
    ]

    successful = []
    failed = []
    retained = []

    for country, source, builder in builders:
        try:
            item_count = builder()
            successful.append({
                "countryIso2": country,
                "itemCount": item_count,
                "dataSource": source,
            })
            print(f"SUCCESS: {country} ({source}) - {item_count} items")
        except Exception as error:
            reason, status = failure_reason(error)
            existing_count = existing_national_pack(country)
            is_retained = existing_count is not None
            failure = {
                "kind": "national",
                "countryIso2": country,
                "dataSource": source,
                "reason": reason,
                "httpStatus": status,
                "generationTimestamp": datetime.now(timezone.utc).isoformat(),
                "retainedExistingPack": is_retained,
                "retainedItemCount": existing_count,
            }
            failed.append(failure)
            if is_retained:
                retained.append({
                    "countryIso2": country,
                    "dataSource": source,
                    "itemCount": existing_count,
                    "reason": reason,
                })
                print(
                    f"RETAINED: {country} existing {existing_count}-item pack "
                    f"after update failure: {reason}"
                )
            else:
                print(f"FAILED: {country} ({source}) - {reason}")

    rebuild_index_if_missing()
    update_failures(failed)

    summary = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "successful": successful,
        "failed": failed,
        "retained": retained,
        "published": successful,
        "availableNationalDatabases": count_available_national_packs(),
    }
    write_json(os.path.join(OUTPUT_ROOT, "national_build_summary.json"), summary)

    print("\nNational pack build summary")
    print("Successfully generated:", ", ".join(
        f"{entry['countryIso2']} ({entry['itemCount']})"
        for entry in successful
    ) or "none")
    print("Failed:", ", ".join(
        f"{entry['countryIso2']} ({entry['reason']})"
        for entry in failed
    ) or "none")
    print("Previously generated packs retained:", ", ".join(
        f"{entry['countryIso2']} ({entry['itemCount']})"
        for entry in retained
    ) or "none")
    print("Published:", ", ".join(
        entry["countryIso2"] for entry in successful
    ) or "none")
    print("Total available national databases:", summary["availableNationalDatabases"])

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
