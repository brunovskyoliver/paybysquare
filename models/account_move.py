import base64
import logging
import requests
from datetime import date
from xml.etree.ElementTree import Element, SubElement, tostring

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

BYSQUARE_HOST = "https://app.bysquare.com"
# Obrázok QR priamo z API (alternatíva je len string a QR si vygenerovať lokálne)
GENERATE_QR_V2 = f"{BYSQUARE_HOST}/api/generateQR_v2"      # vracia Base64 PNG obrázky QR
GENERATE_STR_V2 = f"{BYSQUARE_HOST}/api/generateStringCodes_v2"  # vracia stringy kódov
# Podľa špecifikácie sa pre SK formát nastavuje CountryOptions.Slovak=true. :contentReference[oaicite:1]{index=1}

class AccountMove(models.Model):
    _inherit = "account.move"

    bysquare_qr = fields.Binary("BySquare QR", attachment=True, copy=False)
    bysquare_payload = fields.Text("BySquare XML (Pay)", copy=False)
    bysquare_available = fields.Boolean(
        string="BySquare Available",
        compute='_compute_bysquare_available',
        store=False
    )

    def _make_pay_xml(self):
        """Zloží Pay XML pre SK Pay by Square. Použije:
        - IBAN/BIC zo spoločnosti,
        - Amount = amount_residual alebo amount_total (podľa preferencie),
        - CurrencyCode = EUR,
        - PaymentDueDate = invoice_date_due,
        - OriginatorsReferenceInformation = name/number (napr. FAK/2025/00369),
        - BeneficiaryName = company_id.name,
        - PaymentOptions = paymentorder.
        """
        self.ensure_one()
        company = self.company_id

        if not company.partner_id.bank_ids:
            return None, "Žiadny bankový účet na spoločnosti."
        bank = company.partner_id.bank_ids[0]
        iban = bank.sanitized_acc_number or bank.acc_number
        bic = bank.bank_bic

        if not iban or not bic:
            return None, "Chýba IBAN alebo BIC na bankovom účte spoločnosti."

        amount = self.amount_residual if self.payment_state != "paid" else self.amount_total
        due = self.invoice_date_due or date.today()

        # Define all required namespaces
        NS = {
            "xmlns": "http://www.bysquare.com/bysquare",
            "xmlns:bsqr": "http://www.bysquare.com/bysquare",
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance"
        }
        Pay = Element("Pay", {"xsi:type": "bsqr:Pay"}, **NS)
        
        # Add InvoiceID (clean invoice number)
        invoice_id = (self.name or "").replace("/", "")[:10]  # Max length 10
        if invoice_id:
            SubElement(Pay, "InvoiceID").text = invoice_id

        # Create Payments structure (required wrapper)
        Payments = SubElement(Pay, "Payments")
        Payment = SubElement(Payments, "Payment")

        # Payment Options must be first according to schema
        SubElement(Payment, "PaymentOptions").text = "paymentorder"  # lowercase!

        # Bank Account details
        BankAccounts = SubElement(Payment, "BankAccounts")
        BankAccount = SubElement(BankAccounts, "BankAccount")
        SubElement(BankAccount, "IBAN").text = iban.replace(' ', '')  # Remove spaces from IBAN
        SubElement(BankAccount, "BIC").text = bic

        # Payment details - use euros with 2 decimal places
        SubElement(Payment, "Amount").text = f"{amount:.2f}"
        SubElement(Payment, "CurrencyCode").text = "EUR"
        # SubElement(Payment, "PaymentDueDate").text = fields.Date.to_string(due)
        
        # Variable symbol from payment reference or invoice number
        if self.payment_reference and self.payment_reference.isdigit():
            SubElement(Payment, "VariableSymbol").text = self.payment_reference[:10]  # Max length 10
        elif self.name:
            clean_vs = ''.join(filter(str.isdigit, self.name))
            if clean_vs:
                SubElement(Payment, "VariableSymbol").text = clean_vs[:10]
        
        # Beneficiary name (limited to 70 chars per schema)
        SubElement(Payment, "BeneficiaryName").text = company.name[:70]
        
        # Payment note for better identification
        payment_msg = f"{self.name}" if self.name else "Payment"
        SubElement(Payment, "PaymentNote").text = payment_msg[:140]  # Max length 140

                # Generate XML with proper declaration and encoding
        xml_bytes = tostring(Pay, encoding="utf-8", xml_declaration=True)
        xml_text = xml_bytes.decode("utf-8")
        
        # Log generated XML for debugging
        _logger.info("Generated Pay XML: %s", xml_text)
        
        return xml_text, None

    def action_generate_bysquare_qr(self):
        """Vytvorí Pay XML a zavolá BySquare API na vygenerovanie QR PNG (Base64) pre SK."""
        self.ensure_one()  # Process one invoice at a time
        
        if not self.company_id.bysquare_enable:
            raise UserError("BySquare is not enabled in company settings.")
        
        if self.move_type not in ("out_invoice", "out_refund"):
            raise UserError("BySquare QR codes can only be generated for customer invoices and credit notes.")

        if not (self.company_id.bysquare_username and self.company_id.bysquare_password):
            raise UserError("BySquare username and password must be configured in company settings.")
        
        try:
            xml_text, err = self._make_pay_xml()
            if err:
                raise UserError(err)

            # Strip the XML declaration from the Pay element as it will be included in the wrapper
            if xml_text.startswith('<?xml'):
                xml_text = xml_text[xml_text.find('?>')+2:].strip()

            self.bysquare_payload = xml_text

            # Get appropriate credentials
            username = self.company_id.bysquare_backup_account if self.company_id.bysquare_use_backup else self.company_id.bysquare_username
            password = self.company_id.bysquare_backup_pwd if self.company_id.bysquare_use_backup else self.company_id.bysquare_password
            
            if not username or not password:
                raise UserError("BySquare credentials not configured")
                
            # Create API request body
            body = f"""<?xml version="1.0" encoding="UTF-8"?>
<BySquareXmlDocuments xmlns:xsd="http://www.w3.org/2001/XMLSchema"
                      xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
    <Username>{username}</Username>
    <Password>{password}</Password>
    <CountryOptions>
        <Slovak>true</Slovak>
        <Czech>false</Czech>
    </CountryOptions>
    <Documents>
        {xml_text}
    </Documents>
</BySquareXmlDocuments>"""            # Log request for debugging
            _logger.info("BySquare API Request: %s", body)

            # Make API call
            headers = {"Content-Type": "application/xml"}
            resp = requests.post(GENERATE_QR_V2, 
                              data=body.encode("utf-8"), 
                              headers=headers, 
                              timeout=20)
            
            # Log response for debugging
            _logger.info("BySquare API Response [%s]: %s", resp.status_code, resp.text)
            
            if resp.status_code != 200:
                raise UserError(f"BySquare API Error: {resp.text}")

            # Parse response to get QR code and remaining API calls
            content = resp.text
            
            # Get the QR code
            start = content.find("<PayBySquare>")
            end = content.find("</PayBySquare>")
            if start == -1 or end == -1:
                raise UserError("Invalid response from BySquare API - missing PayBySquare element")
            b64 = content[start + len("<PayBySquare>"):end].strip()
            self.bysquare_qr = b64  # It's already base64 encoded
            
            # Check remaining API calls
            try:
                remaining_start = content.find("<GenerateActionsRemaining>")
                remaining_end = content.find("</GenerateActionsRemaining>")
                if remaining_start != -1 and remaining_end != -1:
                    remaining = int(content[remaining_start + len("<GenerateActionsRemaining>"):remaining_end])
                    self.company_id.bysquare_remaining_calls = remaining
                    
                    # If less than 5 calls remaining, switch to backup credentials
                    if remaining < 5 and not self.company_id.bysquare_use_backup:
                        if self.company_id.bysquare_username2 and self.company_id.bysquare_password2:
                            self.company_id.bysquare_use_backup = True
                            _logger.info("Switching to backup BySquare credentials (remaining calls: %d)", remaining)
                    
                    # Check if we should reset to primary credentials (new month)
                    today = fields.Date.today()
                    if self.company_id.bysquare_use_backup and (not self.company_id.bysquare_last_reset or self.company_id.bysquare_last_reset.month != today.month):
                        self.company_id.bysquare_use_backup = False
                        self.company_id.bysquare_last_reset = today
                        self.company_id.bysquare_remaining_calls = 100
                        _logger.info("New month detected - resetting to primary BySquare credentials")
            except Exception as e:
                _logger.warning("Failed to parse remaining API calls: %s", str(e))

            return True
            
        except requests.RequestException as e:
            _logger.exception("BySquare API request failed")
            raise UserError(f"Failed to connect to BySquare API: {str(e)}")
        except Exception as e:
            _logger.exception("BySquare QR generation failed")
            raise UserError(f"Failed to generate BySquare QR code: {str(e)}")                # Request telo podľa BySquare “generateQR_v2”: BySquareXmlDocuments s CountryOptions Slovak=true a Pay blokom. :contentReference[oaicite:3]{index=3}


    def _should_generate_bysquare(self):
        """Check if BySquare QR should be generated based on customer's bank."""
        self.ensure_one()
        _logger.info("Checking BySquare eligibility for invoice %s", self.name)
        
        if not self.partner_id.bank_ids:
            _logger.info("No bank accounts found for partner %s", self.partner_id.name)
            return False
            
        customer_bank = self.partner_id.bank_ids[0]
        if not customer_bank.sanitized_acc_number:
            _logger.info("No sanitized account number for bank account %s", customer_bank.acc_number)
            return False
            
        bank_code = customer_bank.sanitized_acc_number[4:8]
        supported_bank_codes = ['0900', '1100']  # VUB: 0200, Postova: 6500
        
        is_supported = bank_code not in supported_bank_codes
        _logger.info("Bank code check for %s: code=%s, supported=%s", 
                    self.partner_id.name, bank_code, is_supported)
                    
        return is_supported

    @api.depends('company_id.bysquare_enable', 'move_type', 'state', 'partner_id.bank_ids')
    def _compute_bysquare_available(self):
        """Compute whether BySquare QR is available for this invoice."""
        for move in self:
            move.bysquare_available = (
                move.move_type in ('out_invoice', 'out_refund') and
                move.state == 'posted' and
                move.company_id.bysquare_enable and
                move._should_generate_bysquare()
            )

    def action_post(self):
        """Override to generate BySquare QR code when posting the invoice."""
        res = super().action_post()
        for move in self:
            _logger.info("Post check for %s: type=%s, bysquare_enable=%s", 
                        move.name, move.move_type, move.company_id.bysquare_enable)
            
            should_generate = (move.move_type in ('out_invoice', 'out_refund') and 
                             move.company_id.bysquare_enable and
                             move._should_generate_bysquare())
            
            _logger.info("Should generate BySquare QR for %s: %s", move.name, should_generate)
            
            if should_generate:
                try:
                    move.action_generate_bysquare_qr()
                except Exception as e:
                    _logger.error("Failed to generate BySquare QR for invoice %s: %s", move.name, str(e))
        return res
