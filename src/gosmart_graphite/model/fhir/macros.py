from typing import Any, List, Mapping, Optional, Sequence, Union

from pydantic import BaseModel, Field, model_validator

# Maximum raw FHIR JSON size (in UTF-8 bytes) stored inline in the `resource` property.
# Payloads larger than 4 KB (4096 bytes) must be stored externally via `resourceUri`.
MAX_INLINE_RESOURCE_BYTES: int = 4096

_SYSTEM_SHORT_LABELS: dict[str, str] = {
    "http://loinc.org": "LOINC",
    "http://snomed.info/sct": "SNOMED",
    "http://hl7.org/fhir/sid/icd-10-cm": "ICD-10-CM",
    "http://hl7.org/fhir/sid/icd-10": "ICD-10",
    "http://hl7.org/fhir/sid/icd-9-cm": "ICD-9-CM",
    "http://www.ama-assn.org/go/cpt": "CPT",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "RXNORM",
    "http://unitsofmeasure.org": "UCUM",
    "http://hl7.org/fhir/sid/cvx": "CVX",
    "http://dicom.nema.org/resources/ontology/DCM": "DCM",
    "http://terminology.hl7.org/CodeSystem/v2-0203": "V2-0203",
    "http://terminology.hl7.org/CodeSystem/v2-0074": "V2-0074",
    "http://terminology.hl7.org/CodeSystem/v3-ActCode": "V3-ActCode",
    "http://terminology.hl7.org/CodeSystem/condition-clinical": "COND-CLIN",
    "http://terminology.hl7.org/CodeSystem/condition-ver-status": "COND-VER",
    "http://terminology.hl7.org/CodeSystem/condition-category": "COND-CAT",
    "http://terminology.hl7.org/CodeSystem/observation-category": "OBS-CAT",
    "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation": "OBS-INTERP",
    "http://hl7.org/fhir/sid/us-npi": "NPI",
    "urn:ietf:rfc:3986": "RFC3986",
    "urn:dicom:uid": "DICOM-UID",
}
_SYSTEM_SHORT_LABELS_LOWER: dict[str, str] = {k.lower(): v for k, v in _SYSTEM_SHORT_LABELS.items()}


def shorten_code_system(system: Optional[str]) -> str:
    """Convert a FHIR code system URI or URN into a concise human-readable label (no long URLs)."""
    if not system:
        return ""
    cleaned = system.strip().rstrip("/")
    if not cleaned:
        return ""
    mapped = _SYSTEM_SHORT_LABELS_LOWER.get(cleaned.lower())
    if mapped:
        return mapped
    lower = cleaned.lower()
    if lower.startswith("urn:oid:"):
        return "OID"
    if lower.startswith("urn:"):
        tail = cleaned.rsplit(":", 1)[-1].strip()
        return tail.upper() if tail and len(tail) <= 16 else "URN"
    if "/" in cleaned:
        tail = cleaned.rsplit("/", 1)[-1].strip()
        if tail and not tail.lower().startswith(("http:", "https:")):
            if len(tail) <= 16 and tail.replace("-", "").replace("_", "").isalnum():
                return tail.upper()
            return tail[:16].upper()
    if cleaned.lower().startswith(("http://", "https://")):
        return ""
    return cleaned.upper() if len(cleaned) <= 16 else cleaned[:16].upper()


def format_coding_short(
    system: Optional[str] = None,
    code: Optional[str] = None,
    display: Optional[str] = None,
    text: Optional[str] = None,
) -> str:
    """Format a coding as ``'<text> (<SYS>:<code>)'`` with no long system URLs."""
    label = (text or display or "").strip()
    code_str = (code or "").strip()
    short_sys = shorten_code_system(system)

    if code_str:
        code_tag = f"{short_sys}:{code_str}" if short_sys else code_str
        if label:
            return f"{label} ({code_tag})"
        return f"({code_tag})"
    return label


def format_coding_macro_short(
    macro: Optional[str],
    text: Optional[str] = None,
) -> str:
    """Convert a stored Coding Macro (``'system|code|display'``) into short annotated text."""
    if not macro or not isinstance(macro, str):
        return (text or "").strip()
    parts = macro.split("|", 2)
    system = parts[0] if len(parts) > 0 else None
    code = parts[1] if len(parts) > 1 else None
    display = parts[2] if len(parts) > 2 else None
    return format_coding_short(system=system, code=code, display=display, text=text)


def format_codeable_concept_short(
    codings_or_concepts: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
) -> List[str]:
    """Format FHIR Coding(s) or CodeableConcept(s) into deduplicated short annotated strings."""
    if not codings_or_concepts:
        return []

    items: Sequence[Mapping[str, Any]]
    if isinstance(codings_or_concepts, Mapping):
        items = [codings_or_concepts]
    else:
        items = codings_or_concepts

    result: List[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        if entry and entry not in seen:
            seen.add(entry)
            result.append(entry)

    for item in items:
        if not isinstance(item, Mapping):
            continue
        nested_codings = item.get("coding")
        concept_text = str(item.get("text") or "").strip() or None
        if isinstance(nested_codings, Sequence) and not isinstance(nested_codings, (str, bytes)):
            valid_codings = [c for c in nested_codings if isinstance(c, Mapping)]
            if valid_codings:
                first = valid_codings[0]
                first_display = str(first.get("display") or "").strip() or None
                first_label = (
                    concept_text
                    if (concept_text and concept_text.lower() != (first_display or "").lower())
                    else first_display
                )
                _add(
                    format_coding_short(
                        system=first.get("system"),
                        code=first.get("code"),
                        display=first_display,
                        text=first_label,
                    )
                )
                for c in valid_codings[1:]:
                    _add(
                        format_coding_short(
                            system=c.get("system"),
                            code=c.get("code"),
                            display=c.get("display"),
                        )
                    )
            elif concept_text:
                _add(concept_text)
        elif "code" in item or "system" in item or "display" in item:
            _add(
                format_coding_short(
                    system=item.get("system"),
                    code=item.get("code"),
                    display=item.get("display"),
                    text=concept_text,
                )
            )
        elif concept_text:
            _add(concept_text)

    return result


def format_identifier_macro(
    system: Optional[str] = None,
    value: Optional[str] = None,
) -> List[str]:
    """Canonicalize a FHIR Identifier (system, value) into the search macro array.

    Generates up to three canonical strings:
    1. ``"<system>|<value>"`` (when both system and value are present)
    2. ``"|<value>"`` (when value is present, enabling bare value lookups such as MRN or AccessionNumber)
    3. ``"<system>|"`` (when system is present, enabling system-scoped queries)
    """
    sys_str = (system or "").strip()
    val_str = (value or "").strip()

    entries: List[str] = []
    if sys_str and val_str:
        entries.append(f"{sys_str}|{val_str}")
    if val_str:
        entries.append(f"|{val_str}")
    if sys_str:
        entries.append(f"{sys_str}|")
    return entries


def flatten_identifiers(
    identifiers: Optional[Sequence[Mapping[str, Any]]],
) -> List[str]:
    """Flatten a sequence of raw FHIR Identifier dicts into deduplicated Identifier Macro strings."""
    if not identifiers:
        return []
    result: List[str] = []
    seen: set[str] = set()
    for ident in identifiers:
        if not isinstance(ident, Mapping):
            continue
        for entry in format_identifier_macro(ident.get("system"), ident.get("value")):
            if entry not in seen:
                seen.add(entry)
                result.append(entry)
    return result


def format_coding_macro(
    system: Optional[str] = None,
    code: Optional[str] = None,
    display: Optional[str] = None,
) -> str:
    """Format a FHIR Coding into ``"system|code|display"`` (or ``"system|code"`` when display is absent)."""
    sys_str = (system or "").strip()
    code_str = (code or "").strip()
    disp_str = (display or "").strip()
    if disp_str:
        return f"{sys_str}|{code_str}|{disp_str}"
    return f"{sys_str}|{code_str}"


def flatten_codings(
    codings_or_concepts: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
) -> List[str]:
    """Flatten a FHIR Coding, CodeableConcept, or list of CodeableConcepts into Coding Macro strings."""
    if not codings_or_concepts:
        return []

    items: Sequence[Mapping[str, Any]]
    if isinstance(codings_or_concepts, Mapping):
        items = [codings_or_concepts]
    else:
        items = codings_or_concepts

    result: List[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        nested_codings = item.get("coding")
        if isinstance(nested_codings, Sequence) and not isinstance(nested_codings, (str, bytes)):
            for c in nested_codings:
                if isinstance(c, Mapping):
                    macro = format_coding_macro(c.get("system"), c.get("code"), c.get("display"))
                    if macro not in seen:
                        seen.add(macro)
                        result.append(macro)
        elif "code" in item or "system" in item:
            macro = format_coding_macro(item.get("system"), item.get("code"), item.get("display"))
            if macro not in seen:
                seen.add(macro)
                result.append(macro)
    return result


def format_reference_macro(
    reference: Optional[str] = None,
    display: Optional[str] = None,
) -> str:
    """Format a FHIR Reference into ``"reference|display"`` (or ``"reference"`` when display is absent)."""
    ref_str = (reference or "").strip()
    disp_str = (display or "").strip()
    if disp_str:
        return f"{ref_str}|{disp_str}"
    return ref_str


class CodedValueMacro(BaseModel):
    """Parallel array representation of coded numeric values for Cypher nodes.

    Synchronized by array index across ``codes``, ``numericValues``, and ``units``.
    """

    codes: List[str] = Field(
        default_factory=list,
        description="Coding Macros (system|code|display) for the measured observation or report code",
    )
    numericValues: List[float] = Field(
        default_factory=list,
        description="Numeric measurement values synchronized by index with codes and units",
    )
    units: List[str] = Field(
        default_factory=list,
        description="Unit Coding Macros (system|code|display) synchronized by index with codes and numericValues",
    )

    @model_validator(mode="after")
    def validate_parallel_lengths(self) -> "CodedValueMacro":
        if not (len(self.codes) == len(self.numericValues) == len(self.units)):
            raise ValueError(
                f"CodedValueMacro parallel arrays must have identical lengths; "
                f"got codes={len(self.codes)}, numericValues={len(self.numericValues)}, units={len(self.units)}"
            )
        return self
