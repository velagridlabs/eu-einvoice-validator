from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database, TokenBucketRateLimiter
from app.main import create_app

FACTURAE_VALID = """<?xml version="1.0" encoding="UTF-8"?>
<!-- SYNTHETIC EXAMPLE -->
<fe:Facturae xmlns:fe="http://www.facturae.gob.es/formato/Versiones/Facturaev3_2_2.xml">
  <FileHeader>
    <SchemaVersion>3.2.2</SchemaVersion><Modality>I</Modality><InvoiceIssuerType>EM</InvoiceIssuerType>
    <Batch><BatchIdentifier>B87654323A-2026-118</BatchIdentifier><InvoicesCount>1</InvoicesCount>
      <TotalInvoicesAmount><TotalAmount>968.00</TotalAmount></TotalInvoicesAmount><TotalOutstandingAmount><TotalAmount>968.00</TotalAmount></TotalOutstandingAmount>
      <TotalExecutableAmount><TotalAmount>968.00</TotalAmount></TotalExecutableAmount><InvoiceCurrencyCode>EUR</InvoiceCurrencyCode></Batch>
  </FileHeader>
  <Parties>
    <SellerParty>
      <TaxIdentification><PersonTypeCode>J</PersonTypeCode><ResidenceTypeCode>R</ResidenceTypeCode><TaxIdentificationNumber>B87654323</TaxIdentificationNumber></TaxIdentification>
      <LegalEntity><CorporateName>Sintética Ibérica S.L.</CorporateName>
        <AddressInSpain><Address>Calle Ejemplo 1</Address><PostCode>28001</PostCode><Town>Madrid</Town><Province>Madrid</Province><CountryCode>ESP</CountryCode></AddressInSpain></LegalEntity>
    </SellerParty>
    <BuyerParty>
      <TaxIdentification><PersonTypeCode>F</PersonTypeCode><ResidenceTypeCode>R</ResidenceTypeCode><TaxIdentificationNumber>12345678Z</TaxIdentificationNumber></TaxIdentification>
      <Individual><Name>Cliente</Name><FirstSurname>Ejemplo</FirstSurname>
        <AddressInSpain><Address>Calle Prueba 2</Address><PostCode>08001</PostCode><Town>Barcelona</Town><Province>Barcelona</Province><CountryCode>ESP</CountryCode></AddressInSpain></Individual>
    </BuyerParty>
  </Parties>
  <Invoices>
    <Invoice>
      <InvoiceHeader><InvoiceNumber>A-2026-118</InvoiceNumber><InvoiceDocumentType>FC</InvoiceDocumentType><InvoiceClass>OO</InvoiceClass></InvoiceHeader>
      <InvoiceIssueData><IssueDate>2026-02-12</IssueDate><InvoiceCurrencyCode>EUR</InvoiceCurrencyCode><TaxCurrencyCode>EUR</TaxCurrencyCode><LanguageName>es</LanguageName></InvoiceIssueData>
      <TaxesOutputs>
        <Tax><TaxTypeCode>01</TaxTypeCode><TaxRate>21.00</TaxRate><TaxableBase><TotalAmount>800.00</TotalAmount></TaxableBase><TaxAmount><TotalAmount>168.00</TotalAmount></TaxAmount></Tax>
      </TaxesOutputs>
      <InvoiceTotals>
        <TotalGrossAmount>800.00</TotalGrossAmount><TotalGrossAmountBeforeTaxes>800.00</TotalGrossAmountBeforeTaxes>
        <TotalTaxOutputs>168.00</TotalTaxOutputs><TotalTaxesWithheld>0.00</TotalTaxesWithheld>
        <InvoiceTotal>968.00</InvoiceTotal><TotalOutstandingAmount>968.00</TotalOutstandingAmount><TotalExecutableAmount>968.00</TotalExecutableAmount>
      </InvoiceTotals>
      <Items>
        <InvoiceLine><ItemDescription>Consultoría</ItemDescription><Quantity>2</Quantity><UnitOfMeasure>01</UnitOfMeasure><UnitPriceWithoutTax>400.00</UnitPriceWithoutTax><TotalCost>800.00</TotalCost><GrossAmount>800.00</GrossAmount>
          <TaxesOutputs><Tax><TaxTypeCode>01</TaxTypeCode><TaxRate>21.00</TaxRate><TaxableBase><TotalAmount>800.00</TotalAmount></TaxableBase><TaxAmount><TotalAmount>168.00</TotalAmount></TaxAmount></Tax></TaxesOutputs></InvoiceLine>
      </Items>
      <PaymentDetails><Installment><InstallmentDueDate>2026-03-12</InstallmentDueDate><InstallmentAmount>968.00</InstallmentAmount><PaymentMeans>04</PaymentMeans>
        <AccountToBeCredited><IBAN>ES9121000418450200051332</IBAN><BIC>CAIXESBBXXX</BIC></AccountToBeCredited></Installment></PaymentDetails>
    </Invoice>
  </Invoices>
</fe:Facturae>
"""

VERIFACTU_VALID = """<?xml version="1.0" encoding="UTF-8"?>
<!-- SYNTHETIC EXAMPLE -->
<sum1:RegistroAlta xmlns:sum1="https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroInformacion.xsd">
  <sum1:IDVersion>1.0</sum1:IDVersion>
  <sum1:IDFactura>
    <sum1:IDEmisorFactura>B87654323</sum1:IDEmisorFactura>
    <sum1:NumSerieFactura>A-2026-118</sum1:NumSerieFactura>
    <sum1:FechaExpedicionFactura>12-02-2026</sum1:FechaExpedicionFactura>
  </sum1:IDFactura>
  <sum1:NombreRazonEmisor>Sintética Ibérica S.L.</sum1:NombreRazonEmisor>
  <sum1:TipoFactura>F1</sum1:TipoFactura>
  <sum1:DescripcionOperacion>Consultoría</sum1:DescripcionOperacion>
  <sum1:Destinatarios><sum1:IDDestinatario><sum1:NombreRazon>Cliente Ejemplo</sum1:NombreRazon><sum1:NIF>12345678Z</sum1:NIF></sum1:IDDestinatario></sum1:Destinatarios>
  <sum1:Desglose>
    <sum1:DetalleDesglose>
      <sum1:ClaveRegimen>01</sum1:ClaveRegimen><sum1:CalificacionOperacion>S1</sum1:CalificacionOperacion>
      <sum1:TipoImpositivo>21.00</sum1:TipoImpositivo><sum1:BaseImponibleOimporteNoSujeto>800.00</sum1:BaseImponibleOimporteNoSujeto><sum1:CuotaRepercutida>168.00</sum1:CuotaRepercutida>
    </sum1:DetalleDesglose>
  </sum1:Desglose>
  <sum1:CuotaTotal>168.00</sum1:CuotaTotal>
  <sum1:ImporteTotal>968.00</sum1:ImporteTotal>
  <sum1:Encadenamiento><sum1:PrimerRegistro>S</sum1:PrimerRegistro></sum1:Encadenamiento>
  <sum1:SistemaInformatico>
    <sum1:NombreRazon>Sintética Software S.L.</sum1:NombreRazon><sum1:NIF>B87654323</sum1:NIF>
    <sum1:NombreSistemaInformatico>Synthetic SIF</sum1:NombreSistemaInformatico><sum1:IdSistemaInformatico>SY</sum1:IdSistemaInformatico>
    <sum1:Version>1.0</sum1:Version><sum1:NumeroInstalacion>0001</sum1:NumeroInstalacion>
    <sum1:TipoUsoPosibleSoloVerifactu>S</sum1:TipoUsoPosibleSoloVerifactu><sum1:TipoUsoPosibleMultiOT>N</sum1:TipoUsoPosibleMultiOT>
    <sum1:IndicadorMultiplesOT>N</sum1:IndicadorMultiplesOT>
  </sum1:SistemaInformatico>
  <sum1:FechaHoraHusoGenRegistro>2026-02-12T10:00:00+01:00</sum1:FechaHoraHusoGenRegistro>
  <sum1:TipoHuella>01</sum1:TipoHuella>
  <sum1:Huella>6DA2227A081D6195E8C6E70084D9338D7AE7FD667D56F387F7BE943227CAA0D5</sum1:Huella>
</sum1:RegistroAlta>
"""


@pytest.fixture
def make_client():
    def _make(**overrides) -> TestClient:
        base = {"public_base_url": "https://einvoice.test", "database_path": ":memory:", "ip_hash_salt": "test-salt"}
        settings = Settings(**{**base, **overrides})
        app = create_app(settings=settings, db=Database(":memory:"), rate_limiter=TokenBucketRateLimiter())
        return TestClient(app)

    return _make


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()
