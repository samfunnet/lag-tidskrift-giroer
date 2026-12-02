import argparse
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import warnings
import xml.etree.ElementTree as ET
import zipfile
import polars as pl
from utilities import (
    generate_qrcode_mikaelkirken,
    merge_odt,
)

warnings.filterwarnings("ignore", category=FutureWarning)

# --- Faste stier ---
PROSJEKT_ROT = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = PROSJEKT_ROT / "config.json"
DATA_DIR = PROSJEKT_ROT / "data"
OUTPUT_DIR = PROSJEKT_ROT / "output"
ASSETS_DIR = PROSJEKT_ROT / "assets"
MAL_PATH = PROSJEKT_ROT / "maler" / "giro.odt"
QR_KODE_STI = ASSETS_DIR / "qr-code.svg"

DRAW_NS = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
XLINK_NS = "http://www.w3.org/1999/xlink"


def last_konfigurasjon() -> dict:
    if not CONFIG_PATH.exists():
        print(f"Feil: Finner ikke konfigurasjonsfilen {CONFIG_PATH}.")
        sys.exit(1)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def valider_og_parse_periode(periode: str) -> tuple[str, str]:
    """
    Validerer at periode er på formatet ÅÅÅÅ-N (f.eks. 2026-4).
    Returnerer (periode, utgavekode) f.eks. ("2026-4", "264").
    """
    match = re.match(r"^(\d{4})-(\d+)$", periode.strip())
    if not match:
        print(
            f"Feil: Ugyldig format for periode '{periode}'. Forventet format: ÅÅÅÅ-N (f.eks. 2026-4)."
        )
        sys.exit(1)

    aar, nr = match.groups()
    utgavekode = f"{aar[-2:]}{nr}"
    return periode.strip(), utgavekode


def steg_1_hent_filer_fra_downloads(
    periode: str, config: dict, data_dir: Path
) -> dict[str, Path]:
    download_str = config.get("download_folder")
    fil_specs = config.get("fil_spesifikasjoner")
    if not download_str or not fil_specs:
        print(
            "Feil: 'download_folder' eller 'fil_spesifikasjoner' mangler i config.json."
        )
        sys.exit(1)

    download_dir = Path(download_str).expanduser()
    periode_data_dir = data_dir / periode
    periode_data_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[Steg 1] Henter nyeste eksportfiler fra {download_dir}...")
    hentede_filer: dict[str, Path] = {}

    for spec in fil_specs:
        hint = spec["hint"]
        maal_navn = spec["file"]
        maal_sti = periode_data_dir / maal_navn

        kandidater = []
        if download_dir.exists():
            kandidater = [
                f
                for f in download_dir.glob(hint)
                if f.is_file() and not f.name.startswith("~$")
            ]

        if kandidater:
            nyeste = max(kandidater, key=lambda p: p.stat().st_mtime)
            shutil.copy2(nyeste, maal_sti)
            print(f" Kopiert: {nyeste.name} -> {maal_sti.relative_to(PROSJEKT_ROT)}")
        elif maal_sti.exists():
            print(
                f" Advarsel: Fant ingen '{hint}' i {download_dir}, bruker eksisterende {maal_sti.relative_to(PROSJEKT_ROT)}"
            )
        else:
            print(
                f"Feil: Fant ingen fil som matcher '{hint}' i {download_dir} (og heller ikke {maal_sti})."
            )
            sys.exit(1)

        hentede_filer[maal_navn] = maal_sti

    return hentede_filer


def steg_2_les_og_koble_data(adresser_fil: Path, kid_fil: Path) -> pl.DataFrame:
    print(f"\n[Steg 2] Leser og kobler sammen {adresser_fil.name} og {kid_fil.name}...")
    try:
        adresser_df = pl.read_excel(adresser_fil)
        kid_df = pl.read_excel(kid_fil)
    except Exception as e:
        print(f"Feil ved lesing av Excel-filer: {e}")
        sys.exit(1)

    paakrevde_adresser = [
        "Husholdningsnavn",
        "Adresse",
        "Postnummer",
        "Poststed",
        "Fornavn",
        "Etternavn",
        "Cornerstone-ID",
    ]
    manglende_adr = [k for k in paakrevde_adresser if k not in adresser_df.columns]
    if manglende_adr:
        print(f"Feil: Mangler kolonner i {adresser_fil.name}: {manglende_adr}")
        sys.exit(1)

    paakrevde_kid = ["Cornerstone ID", "KID"]
    manglende_kid = [k for k in paakrevde_kid if k not in kid_df.columns]
    if manglende_kid:
        print(f"Feil: Mangler kolonner i {kid_fil.name}: {manglende_kid}")
        sys.exit(1)

    print(
        f" Rader i {adresser_fil.name}: {len(adresser_df)} | Rader i {kid_fil.name}: {len(kid_df)}"
    )

    adr_clean = adresser_df.with_columns(
        [
            pl.col("Husholdningsnavn").cast(pl.String).fill_null(""),
            pl.col("Adresse").cast(pl.String).fill_null(""),
            pl.col("Poststed").cast(pl.String).fill_null(""),
            pl.col("Fornavn").cast(pl.String).fill_null(""),
            pl.col("Etternavn").cast(pl.String).fill_null(""),
            pl.col("Postnummer")
            .cast(pl.String)
            .fill_null("")
            .str.replace(r"\.0$", "")
            .str.strip_chars()
            .str.zfill(4)
            .alias("Postnummer"),
            pl.col("Cornerstone-ID")
            .cast(pl.String)
            .str.replace(r"\.0$", "")
            .str.strip_chars()
            .alias("_join_id"),
        ]
    )

    kid_clean = kid_df.select(
        [
            pl.col("Cornerstone ID")
            .cast(pl.String)
            .str.replace(r"\.0$", "")
            .str.strip_chars()
            .alias("_join_id"),
            pl.col("KID")
            .cast(pl.String)
            .fill_null("")
            .str.replace(r"\.0$", "")
            .str.strip_chars()
            .alias("KID"),
        ]
    ).unique(subset=["_join_id"], keep="first")

    koblet_df = adr_clean.join(kid_clean, on="_join_id", how="left").drop("_join_id")

    mangler_kid = koblet_df.filter(
        pl.col("KID").is_null() | (pl.col("KID").str.strip_chars() == "")
    )
    if len(mangler_kid) > 0:
        print(
            f"Feil: {len(mangler_kid)} mottaker(e) i {adresser_fil.name} mangler KID-kobling i {kid_fil.name}."
        )
        sys.exit(1)

    print(f" Antall mottakere klare til fletting: {len(koblet_df)}")
    return koblet_df.select(
        [
            "Husholdningsnavn",
            "Adresse",
            "Postnummer",
            "Poststed",
            "Fornavn",
            "Etternavn",
            "Cornerstone-ID",
            "KID",
        ]
    )


def steg_3_forbered_flettedata(
    df: pl.DataFrame, utgavekode: str, output_excel_sti: Path
) -> Path:
    print(f"\n[Steg 3] Forbereder flettedata og lagrer til {output_excel_sti.name}...")
    flette_df = df.with_columns(pl.lit(utgavekode).alias("Utgavekode"))

    output_excel_sti.parent.mkdir(parents=True, exist_ok=True)
    flette_df.write_excel(output_excel_sti)
    print(f" Lagret flette-Excel: {output_excel_sti}")
    return output_excel_sti


def steg_4_generer_qr_kode(utgavekode: str, maal_sti: Path) -> Path:
    url = f"https://bidrag.mikaelkirken.no/{utgavekode}"
    print(f"\n[Steg 4] Genererer Mikaelkirken QR-kode for: {url}")

    maal_sti.parent.mkdir(parents=True, exist_ok=True)
    generate_qrcode_mikaelkirken(url=url, output_file=str(maal_sti))

    print(f" QR-kode lagret: {maal_sti}")
    return maal_sti


def _finn_qr_sti_i_odt(
    odt_fil: Path,
    foretrukne_navn: tuple[str, ...] = ("qr-code", "Image1"),
) -> str:
    """Finner stien til QR-bildet (SVG) i .odt-arkivet ut fra rammenavnet."""
    with zipfile.ZipFile(odt_fil, "r") as zf:
        root = ET.fromstring(zf.read("content.xml"))

    frames = root.findall(f".//{{{DRAW_NS}}}frame")
    for navn in foretrukne_navn:
        for frame in frames:
            if frame.get(f"{{{DRAW_NS}}}name") == navn:
                bilder = [
                    img.get(f"{{{XLINK_NS}}}href")
                    for img in frame.findall(f"{{{DRAW_NS}}}image")
                    if img.get(f"{{{XLINK_NS}}}href")
                ]
                for sti in bilder:
                    if sti.lower().endswith(".svg"):
                        return sti
                if bilder:
                    return bilder[0]

    funnede_navn = [f.get(f"{{{DRAW_NS}}}name") for f in frames]
    raise FileNotFoundError(
        f"Fant ikke QR-ramme {foretrukne_navn} i {odt_fil}. "
        f"Fant følgende rammer i content.xml: {funnede_navn}"
    )


def oppdater_qr_i_odt(mal_sti: Path, qr_svg_sti: Path, ut_mal_sti: Path) -> Path:
    """Lager en kopi av mal_sti der innebygd QR-SVG er erstattet med qr_svg_sti."""
    if not mal_sti.exists():
        print(f"Feil: Finner ikke mal-filen: {mal_sti}")
        sys.exit(1)
    if not qr_svg_sti.exists():
        print(f"Feil: Finner ikke QR-filen: {qr_svg_sti}")
        sys.exit(1)

    target_picture = _finn_qr_sti_i_odt(mal_sti)
    ny_qr_bytes = qr_svg_sti.read_bytes()

    ut_mal_sti.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(mal_sti, "r") as zin, zipfile.ZipFile(ut_mal_sti, "w") as zout:
        # ODF-standarden krever at 'mimetype' ligger først og ukomprimert
        if "mimetype" in zin.namelist():
            zout.writestr(
                "mimetype", zin.read("mimetype"), compress_type=zipfile.ZIP_STORED
            )

        for item in zin.infolist():
            if item.filename == "mimetype":
                continue
            data = (
                ny_qr_bytes
                if item.filename == target_picture
                else zin.read(item.filename)
            )
            zout.writestr(item.filename, data, compress_type=zipfile.ZIP_DEFLATED)

    print(f" Oppdaterte innebygd QR-kode ({target_picture}) i arbeidskopi.")
    return ut_mal_sti


def steg_5_flett_dokumenter(
    mal_sti: Path,
    excel_fil: Path,
    output_dir: Path,
    periode: str,
    limit: int | None = None,
) -> list[Path]:
    print(f"\n[Steg 5] Fletter dokumenter med mal {mal_sti.name}...")
    if not mal_sti.exists():
        print(f"Feil: Finner ikke mal-filen: {mal_sti}")
        sys.exit(1)

    output_dir.mkdir(parents=True, exist_ok=True)

    genererte_filer = merge_odt(
        template_path=mal_sti,
        excel_path=excel_fil,
        output_dir=output_dir,
        output_format="both",
        combine=True,
        limit=limit,
    )

    if not genererte_filer:
        print("Feil: Ingen filer ble generert under flettingen.")
        sys.exit(1)

    pdf_filer = [
        f for f in genererte_filer if isinstance(f, Path) and f.suffix.lower() == ".pdf"
    ]
    if not pdf_filer:
        pdf_filer = list(output_dir.glob("*.pdf"))

    if pdf_filer:
        nyeste_pdf = max(pdf_filer, key=lambda p: p.stat().st_mtime)
        slutt_pdf = output_dir / f"{periode}.pdf"
        if nyeste_pdf.resolve() != slutt_pdf.resolve():
            shutil.move(str(nyeste_pdf), str(slutt_pdf))
            print(f"Ferdig flettet PDF lagret og døpt om til: {slutt_pdf}")
        else:
            print(f"Ferdig flettet PDF lagret: {slutt_pdf}")

        odt_filer = [
            f
            for f in genererte_filer
            if isinstance(f, Path) and f.suffix.lower() == ".odt"
        ]
        if odt_filer:
            nyeste_odt = max(odt_filer, key=lambda p: p.stat().st_mtime)
            slutt_odt = output_dir / f"{periode}.odt"
            if nyeste_odt.resolve() != slutt_odt.resolve():
                shutil.move(str(nyeste_odt), str(slutt_odt))
                print(f"Ferdig flettet ODT lagret og døpt om til: {slutt_odt}")
        return [slutt_pdf]
    else:
        print("Advarsel: Kunne ikke bekrefte opprettet PDF-fil i output-mappen.")
        return genererte_filer


def steg_6_kopier_til_base_folder(periode: str, config: dict, mal_sti: Path = MAL_PATH):
    print("\n[Steg 6] Kopierer ferdige filer til base_folder...")
    base_folder_str = config.get("base_folder")
    if not base_folder_str:
        print("Feil: 'base_folder' mangler i config.json.")
        sys.exit(1)

    base_folder = Path(base_folder_str)
    if not base_folder.exists():
        print(
            f"Feil: Målmappe (base_folder) finnes ikke eller er utilgjengelig: {base_folder}"
        )
        sys.exit(1)

    utgave_mappe = base_folder / f"{periode} Tidskriftet"
    utsending_mappe = utgave_mappe / "til utsending"

    utgave_mappe.mkdir(parents=True, exist_ok=True)
    utsending_mappe.mkdir(parents=True, exist_ok=True)
    print(f" Opprettet mapper i: {utgave_mappe}")

    hovedfiler = [
        (QR_KODE_STI, "qr-code.svg"),
        (mal_sti, "giro.odt"),
        (OUTPUT_DIR / f"{periode}.xlsx", f"{periode}.xlsx"),
    ]
    for kilde, maal_navn in hovedfiler:
        if kilde.exists():
            shutil.copy2(kilde, utgave_mappe / maal_navn)
            print(f" Kopiert: {maal_navn} -> {utgave_mappe}")
        else:
            print(f" Advarsel: Fant ikke fil for kopiering: {kilde}")

    utsending_filer = [
        (OUTPUT_DIR / f"{periode}.pdf", "giroer.pdf"),
        (PROSJEKT_ROT / "maler" / "fraktbrev.pdf", "fraktbrev.pdf"),
    ]
    for kilde, maal_navn in utsending_filer:
        if kilde.exists():
            shutil.copy2(kilde, utsending_mappe / maal_navn)
            print(f" Kopiert: {maal_navn} -> {utsending_mappe}")
        else:
            print(f" Advarsel: Fant ikke fil for kopiering: {kilde}")


def main():
    parser = argparse.ArgumentParser(
        description="Generer Tidsskriftet-giroer fra nyeste eksportfiler i download_folder."
    )
    parser.add_argument(
        "periode",
        help="Periode for utgivelsen på formatet ÅÅÅÅ-N (f.eks. 2026-4).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Begrens antall rader for testkjøring (f.eks. --limit 3).",
    )
    args = parser.parse_args()

    periode, utgavekode = valider_og_parse_periode(args.periode)
    limit = args.limit
    print(
        f"=== Starter giro-generering for periode {periode} (utgavekode: {utgavekode}) ==="
    )

    config = last_konfigurasjon()

    # Steg 1: Hent nyeste Export*.xlsx og Tidsskriftet*.xlsx fra download_folder
    filer = steg_1_hent_filer_fra_downloads(periode, config, DATA_DIR)

    # Steg 2: Koble sammen adresser.xlsx og kid.xlsx
    koblet_df = steg_2_les_og_koble_data(filer["adresser.xlsx"], filer["kid.xlsx"])
    if len(koblet_df) == 0:
        print("Avslutter: Ingen mottakere funnet.")
        sys.exit(0)

    # Steg 3: Forbered flettedata og lagre Excel i output/
    excel_flettefil = OUTPUT_DIR / f"{periode}.xlsx"
    steg_3_forbered_flettedata(koblet_df, utgavekode, excel_flettefil)

    # Steg 4: Generer QR-kode
    steg_4_generer_qr_kode(utgavekode, QR_KODE_STI)

    # Steg 5 og 6: Lag arbeidskopi av malen med fersk QR-kode, flett og arkiver
    with tempfile.TemporaryDirectory() as tmpdir:
        aktiv_mal_sti = Path(tmpdir) / "giro.odt"
        oppdater_qr_i_odt(MAL_PATH, QR_KODE_STI, aktiv_mal_sti)

        # Steg 5: Flett til ferdig PDF
        if limit:
            print(f"\nBegrenser fletting til de første {limit} radene for test.")
        steg_5_flett_dokumenter(
            aktiv_mal_sti, excel_flettefil, OUTPUT_DIR, periode=periode, limit=limit
        )

        # Steg 6: Overfør ferdig struktur til base_folder
        if not limit:
            steg_6_kopier_til_base_folder(periode, config, mal_sti=aktiv_mal_sti)

    print("\n=== Prosess fullført ===")


if __name__ == "__main__":
    main()
