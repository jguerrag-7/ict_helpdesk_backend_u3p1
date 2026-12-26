from datetime import datetime, timedelta
from io import StringIO
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Role, User
from apps.categories.models import Category
from apps.indicators.models import SlaPolicy
from apps.priorities.models import Priority
from apps.tickets.models import Ticket, TicketStatus

GUAYAQUIL = ZoneInfo("America/Guayaquil")


class IndicatorTests(APITestCase):
    """Pruebas de los indicadores y del cumplimiento del SLA."""

    def setUp(self):
        cache.clear()
        self.user = self.create_account("usuario", Role.USER)
        self.technician = self.create_account("tecnico", Role.TECHNICIAN)
        self.supervisor = self.create_account("supervisor", Role.SUPERVISOR)
        self.category = Category.objects.create(name="Equipos")
        self.priority = Priority.objects.create(name="Alta")
        SlaPolicy.objects.create(priority=self.priority, hours=8)

    def create_account(self, username, role):
        return User.objects.create_user(username, f"{username}@test.local", "Clave-Segura#2026", role=role)

    def create_ticket(self, created_at, hours=None, ticket_status=TicketStatus.RESOLVED, **data):
        ticket = Ticket.objects.create(
            title="La pantalla no enciende",
            description="No muestra imagen.",
            category=self.category,
            requester=self.user,
            assigned_to=None if ticket_status == TicketStatus.OPEN else self.technician,
            status=ticket_status,
            resolved_at=created_at + timedelta(hours=hours) if hours is not None else None,
            **{"priority": self.priority, **data},
        )
        Ticket.objects.filter(pk=ticket.pk).update(created_at=created_at)

    def get(self, account=None, **params):
        self.client.force_authenticate(account or self.supervisor)
        return self.client.get("/api/indicators/", params)

    def test_only_supervisor_reads_indicators(self):
        self.assertEqual(self.client.get("/api/indicators/").status_code, status.HTTP_401_UNAUTHORIZED)
        for account, expected in ((self.user, 403), (self.technician, 403), (self.supervisor, 200)):
            self.assertEqual(self.get(account).status_code, expected)

    def test_counts_only_resolved_tickets(self):
        day = datetime(2026, 10, 5, 9, tzinfo=GUAYAQUIL)
        self.create_ticket(day, 8)
        self.create_ticket(day, 8.5, TicketStatus.CLOSED)
        self.create_ticket(day, 1, TicketStatus.CLOSED)
        self.create_ticket(day, None, TicketStatus.IN_PROGRESS)
        self.create_ticket(day, None, TicketStatus.OPEN)
        data = self.get().data
        self.assertEqual((data["total"], data["resolved"]), (5, 3))
        self.assertEqual(data["average_resolution_hours"], 5.8)
        self.assertEqual(data["sla_compliance_percentage"], 66.7)
        self.assertEqual([(g["name"], g["total"]) for g in data["by_category"]], [("Equipos", 5)])
        self.assertEqual([(g["name"], g["total"]) for g in data["by_technician"]], [("tecnico", 4)])

    def test_without_resolved_tickets_values_are_empty(self):
        self.create_ticket(datetime(2026, 10, 5, 9, tzinfo=GUAYAQUIL), None, TicketStatus.OPEN)
        data = self.get().data
        self.assertIsNone(data["average_resolution_hours"])
        self.assertIsNone(data["sla_compliance_percentage"])

    def test_priority_without_policy_is_not_evaluated(self):
        other = Priority.objects.create(name="Otra")
        self.create_ticket(datetime(2026, 10, 5, 9, tzinfo=GUAYAQUIL), 3, priority=other)
        data = self.get().data
        self.assertEqual((data["resolved"], data["average_resolution_hours"]), (1, 3.0))
        self.assertIsNone(data["sla_compliance_percentage"])

    def test_filters_by_local_creation_date_including_both_ends(self):
        for moment in ((4, 23, 59), (5, 0, 0), (6, 23, 59), (7, 0, 0)):
            self.create_ticket(datetime(2026, 10, *moment, tzinfo=GUAYAQUIL), 1)
        self.assertEqual(self.get(date_from="2026-10-05", date_to="2026-10-06").data["total"], 2)
        self.assertEqual(self.get(date_from="2026-10-05", date_to="2026-10-05").data["total"], 1)

    def test_rejects_invalid_dates(self):
        reversed_range = self.get(date_from="2026-10-06", date_to="2026-10-05")
        self.assertEqual(reversed_range.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("menor o igual", str(reversed_range.data["date_from"]))
        self.assertEqual(self.get(date_from="05/10/2026").status_code, status.HTTP_400_BAD_REQUEST)

    def test_policy_hours_must_be_positive(self):
        with self.assertRaises(ValidationError):
            SlaPolicy(priority=Priority.objects.create(name="Media"), hours=0).full_clean()


class GenerateTicketsTests(APITestCase):
    """Pruebas del generador de tickets de las prácticas."""

    FIELDS = ("title", "category__name", "priority__name", "status", "assigned_to__username", "created_at", "resolved_at")

    def generate(self, code):
        call_command("generate_tickets", code, stdout=StringIO())
        generated = Ticket.objects.filter(requester__username__startswith="practica_")
        return list(generated.order_by("pk").values_list(*self.FIELDS))

    def test_needs_initial_catalogs(self):
        with self.assertRaises(CommandError):
            self.generate("A01")

    def test_same_code_gives_same_tickets(self):
        call_command("seed_initial_data", stdout=StringIO())
        first = self.generate("a01")
        self.assertEqual(len(first), 60)
        self.assertEqual(first, self.generate(" A01 "))
        self.assertNotEqual(first, self.generate("A02"))
        self.assertEqual(SlaPolicy.objects.count(), 4)
        self.assertFalse(User.objects.get(username="practica_tecnico_1").has_usable_password())
