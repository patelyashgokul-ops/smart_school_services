from math import isfinite

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


def ref(name, **kwargs):
    return fields.Many2one("school." + name, required=True, check_company=True, ondelete="restrict", **kwargs)


class Route(models.Model):
    _name = "school.route"
    _inherit = "school.owned"
    _description = "School bus trip"

    name = fields.Char(required=True)
    bus = fields.Char(required=True, string="Bus number")
    trip = fields.Selection([("in", "To school"), ("out", "From school")], default="in", required=True)
    capacity = fields.Integer(required=True)
    price = fields.Monetary(required=True, string="Reference fee")
    currency_id = fields.Many2one(related="company_id.currency_id")
    stop_ids = fields.One2many("school.stop", "route_id")
    _single = models.Constraint("UNIQUE(company_id,name,trip)", "This trip already exists.")
    _bus = models.Constraint("UNIQUE(company_id,bus,trip)", "Choose a separate bus for this trip.")
    _capacity = models.Constraint("CHECK(capacity > 0 AND price >= 0)", "Check the capacity and fee.")

    @api.depends("name", "trip", "bus")
    def _compute_display_name(self):
        for r in self:
            r.display_name = f"{r.name} · {r.bus} · {r.trip}"

    @api.constrains("price")
    def _finite_price(self):
        if any(not isfinite(r.price) for r in self):
            raise ValidationError(self.env._("Provide a valid price."))

    def _unused(self):
        self._serialize()
        if self.env["school.bus.assignment"].sudo().search_count([("route_id", "in", self.ids)]):
            raise UserError(self.env._("Keep this trip for its history. Create a new trip for changed service."))

    def write(self, vals):
        if set(vals) - {"stop_ids"}:
            self._unused()
        return super().write(vals)


class Stop(models.Model):
    _name = "school.stop"
    _description = "Bus stop"
    _inherit = "school.owned"
    _order = "sequence, id"

    name = fields.Char(required=True)
    route_id = ref("route")
    sequence = fields.Integer(required=True, default=10)
    time = fields.Float(required=True)
    _name_unique = models.Constraint("UNIQUE(route_id,name)", "Stop already on route.")
    _order_unique = models.Constraint("UNIQUE(route_id,sequence)", "Use a distinct sequence for each stop.")
    _time = models.Constraint("CHECK(time>=0 AND time<24)", "Use local time on a 24-hour clock.")

    def write(self, vals):
        self.route_id._unused()
        if "route_id" in vals:
            raise UserError(self.env._("Create a new stop for another trip."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _before_delete(self):
        self.route_id._unused()


class Rider(models.Model):
    _name = "school.bus.assignment"
    _inherit = "school.owned"
    _description = "Dated bus seat"
    _order = "date_from desc, id desc"
    _rec_name = "pupil"

    admission_no = fields.Char(required=True)
    year_id = ref("year")
    pupil = fields.Char(readonly=True)
    enrollment_id = ref("enrollment", readonly=True)
    route_id = ref("route")
    trip = fields.Selection(related="route_id.trip", store=True)
    pickup_id = ref("stop")
    drop_id = ref("stop")
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    change_reason = fields.Char()
    _dates = models.Constraint("CHECK(date_from<=date_to)", "Invalid bus dates.")

    @api.onchange("year_id")
    def _year_dates(self):
        if self.year_id:
            self.date_from = self.year_id.date_start
            self.date_to = self.year_id.date_end

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access("create")
        clean = []
        for v in vals_list:
            number = v.get("admission_no", "").strip()
            e = self.env["school.enrollment"].sudo().search([
                ("company_id", "=", self.env.company.id), ("year_id", "=", v.get("year_id")),
                ("student_id.admission_no", "=", number)], limit=1)
            if not e:
                raise UserError(self.env._("Check admission number, school and year."))
            clean.append(dict(v, admission_no=number, company_id=self.env.company.id,
                              pupil=e.student_id.display_name, enrollment_id=e.id, change_reason=False))
        return super().create(clean)

    def write(self, vals):
        if set(vals) - {"date_to", "change_reason"} or not (vals.get("change_reason") or "").strip():
            raise AccessError(self.env._("Only shorten an assignment with a recorded reason."))
        if any(not vals.get("date_to") or fields.Date.to_date(vals["date_to"]) >= r.date_to for r in self):
            raise UserError(self.env._("Shorten the old period before making a new assignment."))
        return super().write(vals)

    @api.constrains("route_id", "pickup_id", "drop_id", "date_from", "date_to", "enrollment_id")
    def _validate(self):
        for r in self:
            route = r.route_id
            e = r.sudo().enrollment_id
            r.year_id._serialize()
            route._serialize()
            if (r.year_id.state != "open" or e.year_id != r.year_id or r.company_id != self.env.company
                    or not min(e.placement_ids.mapped("date_from")) <= r.date_from <= r.date_to <= r.year_id.date_end
                    or r.pickup_id.route_id != route or r.drop_id.route_id != route
                    or r.pickup_id.sequence >= r.drop_id.sequence or r.pickup_id.time >= r.drop_id.time):
                raise ValidationError(self.env._("Check year, enrollment, travel dates, stop order and stop times."))
            events = {}
            for other in self.sudo().search([
                ("company_id", "=", r.company_id.id), ("trip", "=", r.trip),
                ("date_from", "<=", r.date_to), ("date_to", ">=", r.date_from),
                "|", ("route_id", "=", route.id), ("enrollment_id", "=", e.id),
            ]):
                if other.id != r.id and other.enrollment_id == e:
                    raise ValidationError(self.env._("This pupil already has a seat for that trip and date."))
                a = max(other.date_from, r.date_from).toordinal()
                b = min(other.date_to, r.date_to).toordinal() + 1
                events[a] = events.get(a, 0) + 1
                events[b] = events.get(b, 0) - 1
            occupied = 0
            for point in sorted(events):
                occupied += events[point]
                if occupied > route.capacity:
                    raise ValidationError(self.env._("This bus is full on at least one requested date."))

