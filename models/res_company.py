from odoo import fields, models
class ResCompany(models.Model):
    _inherit = "res.company"

    bysquare_username = fields.Char("BySquare Username")
    bysquare_password = fields.Char("BySquare Password")
    bysquare_enable   = fields.Boolean("Enable BySquare QR on invoices", default=True)
