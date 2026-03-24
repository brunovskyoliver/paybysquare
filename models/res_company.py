from odoo import fields, models
class ResCompany(models.Model):
    _inherit = "res.company"

    bysquare_username = fields.Char("BySquare Username")
    bysquare_password = fields.Char("BySquare Password")
    bysquare_backup_account = fields.Char("Backup Account Username")
    bysquare_backup_pwd = fields.Char("Backup Account Password")
    bysquare_enable = fields.Boolean("Enable BySquare QR on invoices", default=True)
    bysquare_use_backup = fields.Boolean("Using Backup Account", default=False)
    bysquare_last_reset = fields.Date("Last API Reset Date")
    bysquare_remaining_calls = fields.Integer("Remaining API Calls", default=100)
