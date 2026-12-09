"""Programmatic Factur-X / ZUGFeRD PDF/A-3 fixtures (built with pypdf at test time; nothing binary is committed)."""

from __future__ import annotations

import io
import os
from datetime import datetime, timezone

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from app.samples import FACTURX_BROKEN

FACTURX_VALID = (
    FACTURX_BROKEN.replace("deliberately broken", "valid Factur-X EN 16931")
    .replace("FR1420041010050500013M02607", "FR7630006000011234567890189")
    .replace("<ram:GrandTotalAmount>1318.20", "<ram:GrandTotalAmount>1381.20")
    .replace("<ram:DuePayableAmount>1318.20", "<ram:DuePayableAmount>1381.20")
    .replace("<ram:ApplicableHeaderTradeAgreement>\n", "<ram:ApplicableHeaderTradeAgreement>\n      <ram:BuyerReference>SERVICE-ACHATS-42</ram:BuyerReference>\n", 1)
)

XXE_CII = """<?xml version="1.0"?>
<!DOCTYPE rsm:CrossIndustryInvoice [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"><rsm:ExchangedDocument>&xxe;</rsm:ExchangedDocument></rsm:CrossIndustryInvoice>"""

XMP = """<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/"><pdfaid:part>3</pdfaid:part><pdfaid:conformance>B</pdfaid:conformance></rdf:Description>
<rdf:Description rdf:about="" xmlns:fx="urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#"><fx:DocumentType>INVOICE</fx:DocumentType><fx:DocumentFileName>factur-x.xml</fx:DocumentFileName><fx:Version>1.0</fx:Version><fx:ConformanceLevel>EN 16931</fx:ConformanceLevel></rdf:Description>
</rdf:RDF></x:xmpmeta><?xpacket end="w"?>"""


def make_pdf(attachments: list[tuple[str, bytes | str]] | None = None, *, compress: bool = True, in_names: bool = True,
             in_af: bool = True, declared_size: int | None = None, padding: int = 0, encrypt: bool = False,
             subtype: str = "/text#2Fxml") -> bytes:
    """A one-page PDF/A-3-style document with associated files (/AF + /EmbeddedFiles) and Factur-X XMP."""
    writer = PdfWriter()
    writer.add_blank_page(595, 842)
    names = ArrayObject()
    specs = ArrayObject()
    now = datetime(2026, 1, 22, tzinfo=timezone.utc).strftime("D:%Y%m%d%H%M%S+00'00'")
    for filename, data in attachments or []:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        stream = DecodedStreamObject()
        stream.set_data(raw)
        if compress:
            stream = stream.flate_encode()
        stream[NameObject("/Type")] = NameObject("/EmbeddedFile")
        stream[NameObject("/Subtype")] = NameObject(subtype)
        stream[NameObject("/Params")] = DictionaryObject({
            NameObject("/Size"): NumberObject(len(raw) if declared_size is None else declared_size),
            NameObject("/ModDate"): TextStringObject(now),
        })
        ef_ref = writer._add_object(stream)
        spec = DictionaryObject({
            NameObject("/Type"): NameObject("/Filespec"),
            NameObject("/F"): TextStringObject(filename),
            NameObject("/UF"): TextStringObject(filename),
            NameObject("/Desc"): TextStringObject("Factur-X invoice"),
            NameObject("/AFRelationship"): NameObject("/Alternative"),
            NameObject("/EF"): DictionaryObject({NameObject("/F"): ef_ref, NameObject("/UF"): ef_ref}),
        })
        spec_ref = writer._add_object(spec)
        names.extend([TextStringObject(filename), spec_ref])
        specs.append(spec_ref)
    root = writer._root_object
    if in_names and names:
        root[NameObject("/Names")] = DictionaryObject({
            NameObject("/EmbeddedFiles"): DictionaryObject({NameObject("/Names"): names}),
        })
    if in_af and specs:
        root[NameObject("/AF")] = specs
    meta = DecodedStreamObject()
    meta.set_data(XMP.encode("utf-8"))
    meta[NameObject("/Type")] = NameObject("/Metadata")
    meta[NameObject("/Subtype")] = NameObject("/XML")
    root[NameObject("/Metadata")] = writer._add_object(meta)
    if padding:
        pad = DecodedStreamObject()
        pad.set_data(os.urandom(padding))  # incompressible bytes → raises the PDF size
        root[NameObject("/PieceInfo")] = writer._add_object(pad)
    if encrypt:
        writer.encrypt("user-secret", "owner-secret", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
