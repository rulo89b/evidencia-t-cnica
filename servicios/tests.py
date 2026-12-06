
import io
import uuid
import tempfile

from PIL import Image
from zipfile import ZipFile

from django.contrib.auth.models import AnonymousUser

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.core.exceptions import PermissionDenied
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from .services import (
    create_job,
    reassign_job,
    create_template_photo,
    capture_job_photo,
    complete_job,
    can_download_job_evidence,
    generate_job_evidence_zip,
)
from .models import Job, JobPhotoSlot, JobAssignment
from grupos.services import create_group
from grupos.models import GroupMember


from .models import Template, TemplatePhoto

User = get_user_model()


class TemplateTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="tecnico",
            email="tecnico@example.com",
            password="test12345",
        )

        self.template = Template.objects.create(
            owner=self.user,
            name="Instalación",
            description="Instalación de equipo de microondas",
        )

    def test_create_template(self):
        self.assertEqual(self.template.name, "Instalación")
        self.assertEqual(self.template.owner, self.user)
        self.assertIsNone(self.template.deleted_at)

    def test_template_owner(self):
        other_user = User.objects.create_user(
            username="otro_tecnico",
            email="otro@example.com",
            password="test12345",
        )

        Template.objects.create(
            owner=other_user,
            name="Desmontaje",
        )

        templates = Template.objects.filter(owner=self.user)

        self.assertEqual(templates.count(), 1)
        self.assertEqual(templates.first(), self.template)

    def test_soft_delete_template(self):
        photo = TemplatePhoto.objects.create(
            template=self.template,
            position=1,
            title="Vista general",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.template.deleted_at = timezone.now()
        self.template.save()

        self.assertTrue(
            Template.objects.filter(pk=self.template.pk).exists()
        )

        self.assertFalse(
            Template.objects.filter(
                pk=self.template.pk,
                deleted_at__isnull=True,
            ).exists()
        )

        self.assertTrue(
            TemplatePhoto.objects.filter(pk=photo.pk).exists()
        )


class TemplatePhotoTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="tecnico",
            email="tecnico@example.com",
            password="test12345",
        )

        self.template = Template.objects.create(
            owner=self.user,
            name="Instalación",
        )

        self.photo = TemplatePhoto.objects.create(
            template=self.template,
            position=1,
            title="Fachada",
            stage=TemplatePhoto.Stage.BEFORE,
        )

    def test_create_template_photo(self):
        self.assertEqual(self.photo.template, self.template)
        self.assertEqual(self.photo.position, 1)
        self.assertTrue(self.photo.is_required)

    def test_duplicate_position_same_template(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TemplatePhoto.objects.create(
                    template=self.template,
                    position=1,
                    title="Otra fotografía",
                    stage=TemplatePhoto.Stage.AFTER,
                )

    def test_same_position_different_template(self):
        other_template = Template.objects.create(
            owner=self.user,
            name="Desmontaje",
        )

        photo = TemplatePhoto.objects.create(
            template=other_template,
            position=1,
            title="Vista general",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.assertEqual(photo.position, 1)

    def test_invalid_position(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TemplatePhoto.objects.create(
                    template=self.template,
                    position=0,
                    title="Fotografía inválida",
                    stage=TemplatePhoto.Stage.BEFORE,
                )

    def test_invalid_stage(self):
        photo = TemplatePhoto(
            template=self.template,
            position=2,
            title="Fotografía inválida",
            stage="invalid",
        )

        with self.assertRaises(ValidationError):
            photo.full_clean()


class JobTests(TestCase):

    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin",
            email="admin@example.com",
            password="test12345",
        )

        self.member = User.objects.create_user(
            username="tecnico",
            email="tecnico@example.com",
            password="test12345",
        )

        self.group = create_group(
            user=self.admin,
            name="Instalaciones Norte",
        )

        GroupMember.objects.create(
            group=self.group,
            user=self.member,
        )

        self.template = Template.objects.create(
            owner=self.admin,
            name="Instalación",
        )

        self.photo = TemplatePhoto.objects.create(
            template=self.template,
            position=1,
            title="Fachada",
            stage=TemplatePhoto.Stage.BEFORE,
        )

    def create_individual_job(self):
        return create_job(
            user=self.admin,
            template=self.template,
            site_name="Sitio Norte",
        )

    def create_group_job(self):
        return create_job(
            user=self.admin,
            template=self.template,
            site_name="Sitio Norte",
            group=self.group,
            assigned_to=self.member,
        )

    def test_create_individual_job(self):
        job = self.create_individual_job()

        self.assertEqual(job.created_by, self.admin)
        self.assertEqual(job.assigned_to, self.admin)
        self.assertIsNone(job.group)
        self.assertEqual(job.status, Job.Status.PENDING)

    def test_create_group_job(self):
        job = self.create_group_job()

        self.assertEqual(job.group, self.group)
        self.assertEqual(job.assigned_to, self.member)

    def test_photo_slots_are_created(self):
        job = self.create_individual_job()

        slot = job.photo_slots.get()

        self.assertEqual(slot.title, self.photo.title)
        self.assertEqual(slot.position, self.photo.position)
        self.assertEqual(slot.stage, self.photo.stage)
        self.assertEqual(slot.template_photo, self.photo)
        self.assertFalse(slot.is_captured)

    def test_template_changes_do_not_affect_job(self):
        job = self.create_individual_job()

        self.photo.title = "Nuevo título"
        self.photo.save()

        slot = job.photo_slots.get()

        self.assertEqual(slot.title, "Fachada")

    def test_initial_assignment_is_created(self):
        job = self.create_individual_job()

        assignment = job.assignments.get()

        self.assertEqual(assignment.assigned_to, self.admin)
        self.assertEqual(
            assignment.reason,
            JobAssignment.Reason.INITIAL,
        )
        self.assertIsNone(assignment.ended_at)

    def test_cannot_use_another_users_template(self):
        with self.assertRaises(PermissionDenied):
            create_job(
                user=self.member,
                template=self.template,
                site_name="Sitio Norte",
            )

    def test_cannot_use_deleted_template(self):
        self.template.deleted_at = timezone.now()
        self.template.save()

        with self.assertRaises(ValidationError):
            self.create_individual_job()

    def test_reassign_job(self):
        job = self.create_group_job()

        previous_assignment = job.assignments.get()

        reassign_job(
            job=job,
            user=self.admin,
            new_assignee=self.admin,
        )

        job.refresh_from_db()
        previous_assignment.refresh_from_db()

        self.assertEqual(job.assigned_to, self.admin)
        self.assertIsNotNone(previous_assignment.ended_at)
        self.assertEqual(job.assignments.count(), 2)

        current_assignment = job.assignments.get(
            ended_at__isnull=True,
        )

        self.assertEqual(
            current_assignment.assigned_to,
            self.admin,
        )

        self.assertEqual(
            current_assignment.reason,
            JobAssignment.Reason.ADMIN_REASSIGNMENT,
        )

    def test_cannot_have_two_active_assignments(self):
        job = self.create_individual_job()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                JobAssignment.objects.create(
                    job=job,
                    assigned_to=self.member,
                    assigned_by=self.admin,
                    reason=JobAssignment.Reason.INITIAL,
                )

    def test_member_cannot_reassign_job(self):
        job = self.create_group_job()

        with self.assertRaises(PermissionDenied):
            reassign_job(
                job=job,
                user=self.member,
                new_assignee=self.admin,
            )


class TemplateViewTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="tecnico",
            email="tecnico@example.com",
            password="test12345",
        )

        self.other_user = User.objects.create_user(
            username="otro",
            email="otro@example.com",
            password="test12345",
        )

        self.template = Template.objects.create(
            owner=self.user,
            name="Instalación",
        )

        self.other_template = Template.objects.create(
            owner=self.other_user,
            name="Plantilla ajena",
        )

        self.client.force_login(self.user)

    def test_template_list_requires_login(self):
        self.client.logout()

        response = self.client.get(
            reverse("servicios:template_list")
        )

        self.assertEqual(response.status_code, 302)

    def test_list_only_own_active_templates(self):
        Template.objects.create(
            owner=self.user,
            name="Plantilla eliminada",
            deleted_at=timezone.now(),
        )

        response = self.client.get(
            reverse("servicios:template_list")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Instalación")
        self.assertNotContains(response, "Plantilla ajena")
        self.assertNotContains(response, "Plantilla eliminada")

    def test_create_template(self):
        response = self.client.post(
            reverse("servicios:template_create"),
            {
                "name": "Desmontaje",
                "description": "Retiro de equipos",
            },
        )

        self.assertRedirects(
            response,
            reverse("servicios:template_list"),
        )

        template = Template.objects.get(
            name="Desmontaje"
        )

        self.assertEqual(template.owner, self.user)

    def test_update_own_template(self):
        response = self.client.post(
            reverse(
                "servicios:template_update",
                args=[self.template.pk],
            ),
            {
                "name": "Instalación modificada",
                "description": "Nueva descripción",
            },
        )

        self.assertRedirects(
            response,
            reverse("servicios:template_list"),
        )

        self.template.refresh_from_db()

        self.assertEqual(
            self.template.name,
            "Instalación modificada",
        )

    def test_cannot_update_another_users_template(self):
        response = self.client.post(
            reverse(
                "servicios:template_update",
                args=[self.other_template.pk],
            ),
            {
                "name": "Cambio no autorizado",
                "description": "",
            },
        )

        self.assertEqual(response.status_code, 404)

        self.other_template.refresh_from_db()

        self.assertEqual(
            self.other_template.name,
            "Plantilla ajena",
        )

    def test_soft_delete_template(self):
        response = self.client.post(
            reverse(
                "servicios:template_delete",
                args=[self.template.pk],
            )
        )

        self.assertRedirects(
            response,
            reverse("servicios:template_list"),
        )

        self.template.refresh_from_db()

        self.assertIsNotNone(self.template.deleted_at)

    def test_cannot_delete_another_users_template(self):
        response = self.client.post(
            reverse(
                "servicios:template_delete",
                args=[self.other_template.pk],
            )
        )

        self.assertEqual(response.status_code, 404)

        self.other_template.refresh_from_db()

        self.assertIsNone(
            self.other_template.deleted_at
        )

    def test_delete_confirmation_does_not_delete(self):
        response = self.client.get(
            reverse(
                "servicios:template_delete",
                args=[self.template.pk],
            )
        )

        self.assertEqual(response.status_code, 200)

        self.template.refresh_from_db()

        self.assertIsNone(self.template.deleted_at)

    def test_cannot_edit_deleted_template(self):
        self.template.deleted_at = timezone.now()
        self.template.save()

        response = self.client.get(
            reverse(
                "servicios:template_update",
                args=[self.template.pk],
            )
        )

        self.assertEqual(response.status_code, 404)


class TemplatePhotoViewTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="tecnico",
            email="tecnico@example.com",
            password="test12345",
        )

        self.other_user = User.objects.create_user(
            username="otro",
            email="otro@example.com",
            password="test12345",
        )

        self.template = Template.objects.create(
            owner=self.user,
            name="Instalación MW",
        )

        self.first_photo = create_template_photo(
            template=self.template,
            title="Fachada",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.second_photo = create_template_photo(
            template=self.template,
            title="Antena instalada",
            stage=TemplatePhoto.Stage.AFTER,
        )

        self.third_photo = create_template_photo(
            template=self.template,
            title="Vista final",
            stage=TemplatePhoto.Stage.AFTER,
        )

        self.detail_url = reverse(
            "servicios:template_detail",
            args=[self.template.pk],
        )

        self.client.force_login(self.user)

    def photo_url(self, action, photo):
        return reverse(
            f"servicios:template_photo_{action}",
            args=[self.template.pk, photo.pk],
        )

    def test_template_detail(self):
        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fachada")
        self.assertContains(response, "Antena instalada")
        self.assertContains(response, "Vista final")

    def test_create_photo(self):
        response = self.client.post(
            reverse(
                "servicios:template_photo_create",
                args=[self.template.pk],
            ),
            {
                "title": "Gabinete",
                "instructions": "Mostrar conexiones",
                "stage": "during",
                "is_required": "on",
            },
        )

        self.assertRedirects(response, self.detail_url)

        photo = self.template.photos.get(
            title="Gabinete"
        )

        self.assertEqual(photo.position, 4)
        self.assertTrue(photo.is_required)

    def test_update_photo(self):
        response = self.client.post(
            self.photo_url("update", self.first_photo),
            {
                "title": "Fachada modificada",
                "instructions": "Vista completa",
                "stage": "before",
            },
        )

        self.assertRedirects(response, self.detail_url)

        self.first_photo.refresh_from_db()

        self.assertEqual(
            self.first_photo.title,
            "Fachada modificada",
        )

        self.assertFalse(self.first_photo.is_required)
        self.assertEqual(self.first_photo.position, 1)

    def test_delete_photo_reorders_positions(self):
        response = self.client.post(
            self.photo_url("delete", self.second_photo)
        )

        self.assertRedirects(response, self.detail_url)

        self.assertFalse(
            TemplatePhoto.objects.filter(
                pk=self.second_photo.pk
            ).exists()
        )

        self.third_photo.refresh_from_db()

        self.assertEqual(self.third_photo.position, 2)

    def test_move_photo_up(self):
        response = self.client.post(
            self.photo_url("move", self.second_photo),
            {"direction": "up"},
        )

        self.assertRedirects(response, self.detail_url)

        self.first_photo.refresh_from_db()
        self.second_photo.refresh_from_db()

        self.assertEqual(self.first_photo.position, 2)
        self.assertEqual(self.second_photo.position, 1)

    def test_move_photo_down(self):
        response = self.client.post(
            self.photo_url("move", self.first_photo),
            {"direction": "down"},
        )

        self.assertRedirects(response, self.detail_url)

        self.first_photo.refresh_from_db()
        self.second_photo.refresh_from_db()

        self.assertEqual(self.first_photo.position, 2)
        self.assertEqual(self.second_photo.position, 1)

    def test_cannot_move_first_photo_up(self):
        response = self.client.post(
            self.photo_url("move", self.first_photo),
            {"direction": "up"},
        )

        self.assertRedirects(response, self.detail_url)

        self.first_photo.refresh_from_db()

        self.assertEqual(self.first_photo.position, 1)

    def test_cannot_move_last_photo_down(self):
        response = self.client.post(
            self.photo_url("move", self.third_photo),
            {"direction": "down"},
        )

        self.assertRedirects(response, self.detail_url)

        self.third_photo.refresh_from_db()

        self.assertEqual(self.third_photo.position, 3)

    def test_invalid_move_direction(self):
        response = self.client.post(
            self.photo_url("move", self.first_photo),
            {"direction": "invalid"},
        )

        self.assertEqual(response.status_code, 400)

    def test_cannot_access_another_users_template(self):
        self.client.force_login(self.other_user)

        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, 404)

    def test_cannot_modify_another_users_photos(self):
        self.client.force_login(self.other_user)

        for action in ("update", "delete", "move"):
            with self.subTest(action=action):
                response = self.client.post(
                    self.photo_url(
                        action,
                        self.first_photo,
                    ),
                    {"direction": "down"},
                )

                self.assertEqual(
                    response.status_code,
                    404,
                )

        self.first_photo.refresh_from_db()

        self.assertEqual(self.first_photo.position, 1)
        self.assertEqual(self.first_photo.title, "Fachada")

    def test_deleting_photo_preserves_job_slot(self):
        job = create_job(
            user=self.user,
            template=self.template,
            site_name="Sitio Norte",
        )

        slot = job.photo_slots.get(position=1)

        response = self.client.post(
            self.photo_url("delete", self.first_photo)
        )

        self.assertRedirects(response, self.detail_url)

        slot.refresh_from_db()

        self.assertIsNone(slot.template_photo_id)
        self.assertEqual(slot.title, "Fachada")
        self.assertEqual(slot.position, 1)
        self.assertEqual(job.photo_slots.count(), 3)


class JobViewTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="tecnico",
            email="tecnico@example.com",
            password="test12345",
        )

        self.other_user = User.objects.create_user(
            username="otro",
            email="otro@example.com",
            password="test12345",
        )

        self.template = Template.objects.create(
            owner=self.user,
            name="Instalación MW",
        )

        self.other_template = Template.objects.create(
            owner=self.other_user,
            name="Plantilla ajena",
        )

        self.photo = create_template_photo(
            template=self.template,
            title="Fachada",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.job = create_job(
            user=self.user,
            template=self.template,
            site_name="Sitio Norte",
        )

        self.other_job = create_job(
            user=self.other_user,
            template=self.other_template,
            site_name="Sitio ajeno",
        )

        self.client.force_login(self.user)

    def test_job_list_requires_login(self):
        self.client.logout()

        response = self.client.get(
            reverse("servicios:job_list")
        )

        self.assertEqual(response.status_code, 302)

    def test_list_only_assigned_jobs(self):
        response = self.client.get(
            reverse("servicios:job_list")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sitio Norte")
        self.assertNotContains(response, "Sitio ajeno")

    def test_job_create_page(self):
        response = self.client.get(
            reverse("servicios:job_create")
        )

        self.assertEqual(response.status_code, 200)

        self.assertContains(
            response,
            "Instalación MW",
        )

        self.assertNotContains(
            response,
            "Plantilla ajena",
        )

    def test_create_job(self):
        response = self.client.post(
            reverse("servicios:job_create"),
            {
                "template": self.template.pk,
                "site_name": "Sitio Sur",
                "notes": "Instalación nueva",
                "due_date": "",
            },
        )

        job = Job.objects.get(
            site_name="Sitio Sur"
        )

        self.assertRedirects(
            response,
            reverse(
                "servicios:job_detail",
                args=[job.pk],
            ),
        )

        self.assertEqual(job.created_by, self.user)
        self.assertEqual(job.assigned_to, self.user)
        self.assertIsNone(job.group)
        self.assertEqual(job.status, Job.Status.PENDING)

    def test_create_job_generates_slots(self):
        self.client.post(
            reverse("servicios:job_create"),
            {
                "template": self.template.pk,
                "site_name": "Sitio Nuevo",
            },
        )

        job = Job.objects.get(
            site_name="Sitio Nuevo"
        )

        self.assertEqual(job.photo_slots.count(), 1)

        slot = job.photo_slots.get()

        self.assertEqual(slot.title, self.photo.title)
        self.assertEqual(slot.position, self.photo.position)

    def test_create_job_generates_assignment(self):
        self.client.post(
            reverse("servicios:job_create"),
            {
                "template": self.template.pk,
                "site_name": "Sitio Nuevo",
            },
        )

        job = Job.objects.get(
            site_name="Sitio Nuevo"
        )

        assignment = job.assignments.get()

        self.assertEqual(assignment.assigned_to, self.user)
        self.assertIsNone(assignment.ended_at)

        self.assertEqual(
            assignment.reason,
            JobAssignment.Reason.INITIAL,
        )

    def test_cannot_create_job_with_foreign_template(self):
        response = self.client.post(
            reverse("servicios:job_create"),
            {
                "template": self.other_template.pk,
                "site_name": "Trabajo inválido",
            },
        )

        self.assertEqual(response.status_code, 200)

        self.assertFalse(
            Job.objects.filter(
                site_name="Trabajo inválido"
            ).exists()
        )

    def test_cannot_create_job_with_deleted_template(self):
        self.template.deleted_at = timezone.now()
        self.template.save()

        response = self.client.post(
            reverse("servicios:job_create"),
            {
                "template": self.template.pk,
                "site_name": "Trabajo inválido",
            },
        )

        self.assertEqual(response.status_code, 200)

        self.assertFalse(
            Job.objects.filter(
                site_name="Trabajo inválido"
            ).exists()
        )

    def test_job_detail(self):
        response = self.client.get(
            reverse(
                "servicios:job_detail",
                args=[self.job.pk],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sitio Norte")
        self.assertContains(response, "Fachada")

    def test_cannot_access_another_users_job(self):
        response = self.client.get(
            reverse(
                "servicios:job_detail",
                args=[self.other_job.pk],
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_initial_job_progress(self):
        response = self.client.get(
            reverse(
                "servicios:job_detail",
                args=[self.job.pk],
            )
        )

        self.assertEqual(
            response.context["required_total"],
            1,
        )

        self.assertEqual(
            response.context["required_captured"],
            0,
        )

        self.assertEqual(
            response.context["progress"],
            0,
        )

    def test_job_remains_accessible_after_template_deletion(self):
        self.template.deleted_at = timezone.now()
        self.template.save()

        response = self.client.get(
            reverse(
                "servicios:job_detail",
                args=[self.job.pk],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fachada")


class JobPhotoCaptureTests(TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        media_override = override_settings(
            MEDIA_ROOT=self.temp_dir.name,
        )
        media_override.enable()
        self.addCleanup(media_override.disable)

        self.user = User.objects.create_user(
            username="tecnico_captura",
            email="captura@example.com",
            password="Test12345!",
        )

        self.other_user = User.objects.create_user(
            username="otro_captura",
            email="otro_captura@example.com",
            password="Test12345!",
        )

        template = Template.objects.create(
            owner=self.user,
            name="Inspección",
        )

        TemplatePhoto.objects.create(
            template=template,
            position=1,
            title="Fachada",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.job = create_job(
            user=self.user,
            template=template,
            site_name="Sitio Norte",
        )

        self.slot = self.job.photo_slots.get()

        self.capture_url = reverse(
            "servicios:job_photo_capture",
            args=[self.job.pk, self.slot.pk],
        )

        self.complete_url = reverse(
            "servicios:job_complete",
            args=[self.job.pk],
        )

        self.client.force_login(self.user)

    def make_image(self, name="foto.png"):
        buffer = io.BytesIO()

        Image.new(
            "RGB",
            (20, 20),
            color="blue",
        ).save(buffer, format="PNG")

        return SimpleUploadedFile(
            name,
            buffer.getvalue(),
            content_type="image/png",
        )

    def test_capture_page(self):
        response = self.client.get(self.capture_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fachada")

    def test_capture_photo_starts_job(self):
        response = self.client.post(
            self.capture_url,
            {"photo": self.make_image()},
        )

        self.assertRedirects(
            response,
            reverse(
                "servicios:job_detail",
                args=[self.job.pk],
            ),
        )

        self.slot.refresh_from_db()
        self.job.refresh_from_db()

        self.assertTrue(self.slot.is_captured)
        self.assertEqual(self.slot.captured_by, self.user)
        self.assertIsNotNone(self.slot.captured_at)

        self.assertEqual(
            self.job.status,
            Job.Status.IN_PROGRESS,
        )
        self.assertIsNotNone(self.job.started_at)

    def test_replace_photo(self):
        self.client.post(
            self.capture_url,
            {"photo": self.make_image("primera.png")},
        )

        self.slot.refresh_from_db()
        old_name = self.slot.photo_path.name
        storage = self.slot.photo_path.storage

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                self.capture_url,
                {"photo": self.make_image("segunda.png")},
            )

        self.slot.refresh_from_db()

        self.assertNotEqual(
            self.slot.photo_path.name,
            old_name,
        )
        self.assertTrue(
            storage.exists(self.slot.photo_path.name)
        )
        self.assertFalse(storage.exists(old_name))

    def test_reject_invalid_file(self):
        invalid_file = SimpleUploadedFile(
            "archivo.txt",
            b"Esto no es una imagen",
            content_type="text/plain",
        )

        response = self.client.post(
            self.capture_url,
            {"photo": invalid_file},
        )

        self.assertEqual(response.status_code, 200)

        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_captured)

    def test_other_user_cannot_capture(self):
        self.client.force_login(self.other_user)

        response = self.client.post(
            self.capture_url,
            {"photo": self.make_image()},
        )

        self.assertEqual(response.status_code, 404)

    def test_cannot_complete_without_required_photo(self):
        response = self.client.post(self.complete_url)

        self.assertRedirects(
            response,
            reverse(
                "servicios:job_detail",
                args=[self.job.pk],
            ),
        )

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.status,
            Job.Status.PENDING,
        )

    def test_complete_job(self):
        self.client.post(
            self.capture_url,
            {"photo": self.make_image()},
        )

        self.client.post(self.complete_url)

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.status,
            Job.Status.COMPLETED,
        )
        self.assertIsNotNone(self.job.completed_at)

    def test_cannot_replace_after_completion(self):
        self.client.post(
            self.capture_url,
            {"photo": self.make_image()},
        )

        self.client.post(self.complete_url)

        response = self.client.post(
            self.capture_url,
            {"photo": self.make_image("otra.png")},
        )

        self.assertEqual(response.status_code, 400)


class GroupJobViewTests(TestCase):

    def setUp(self):
        self.admin_user = User.objects.create_user(
            username="admin_trabajos",
            email="admin_trabajos@example.com",
            password="Test12345!",
        )

        self.member = User.objects.create_user(
            username="tecnico_grupo",
            email="tecnico_grupo@example.com",
            password="Test12345!",
        )

        self.outsider = User.objects.create_user(
            username="tecnico_externo",
            email="tecnico_externo@example.com",
            password="Test12345!",
        )

        self.group = create_group(
            user=self.admin_user,
            name="Cuadrilla Norte",
        )

        GroupMember.objects.create(
            group=self.group,
            user=self.member,
            role=GroupMember.Role.MEMBER,
        )

        self.template = Template.objects.create(
            owner=self.admin_user,
            name="Instalación MW",
        )

        self.foreign_template = Template.objects.create(
            owner=self.outsider,
            name="Plantilla externa",
        )

        TemplatePhoto.objects.create(
            template=self.template,
            position=1,
            title="Vista general",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.url = reverse(
            "servicios:group_job_create",
            args=[self.group.pk],
        )

        self.client.force_login(self.admin_user)

    def valid_data(self):
        return {
            "template": str(self.template.pk),
            "assigned_to": str(self.member.pk),
            "site_name": "Sitio Hermosillo Norte",
            "notes": "Instalación nueva",
            "due_date": "",
        }

    def test_requires_login(self):
        self.client.logout()

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)

    def test_member_cannot_create_group_job(self):
        self.client.force_login(self.member)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 404)

    def test_outsider_cannot_create_group_job(self):
        self.client.force_login(self.outsider)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 404)

    def test_form_only_shows_admin_templates(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Instalación MW")
        self.assertNotContains(response, "Plantilla externa")

    def test_form_only_shows_group_members(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tecnico_grupo")
        self.assertNotContains(response, "tecnico_externo")

    def test_admin_creates_group_job(self):
        response = self.client.post(
            self.url,
            self.valid_data(),
        )

        self.assertRedirects(
            response,
            reverse(
                "grupos:group_detail",
                args=[self.group.pk],
            ),
        )

        job = Job.objects.get(
            site_name="Sitio Hermosillo Norte"
        )

        self.assertEqual(job.group, self.group)
        self.assertEqual(job.created_by, self.admin_user)
        self.assertEqual(job.assigned_to, self.member)
        self.assertEqual(job.template, self.template)

        self.assertEqual(job.photo_slots.count(), 1)

        assignment = job.assignments.get()

        self.assertEqual(
            assignment.assigned_to,
            self.member,
        )
        self.assertIsNone(assignment.ended_at)

    def test_cannot_use_foreign_template(self):
        data = self.valid_data()
        data["template"] = str(self.foreign_template.pk)

        response = self.client.post(self.url, data)

        self.assertEqual(response.status_code, 200)

        self.assertFalse(
            Job.objects.filter(
                site_name="Sitio Hermosillo Norte",
                group=self.group,
            ).exists()
        )

    def test_cannot_assign_outsider(self):
        data = self.valid_data()
        data["assigned_to"] = str(self.outsider.pk)

        response = self.client.post(self.url, data)

        self.assertEqual(response.status_code, 200)

        self.assertFalse(
            Job.objects.filter(
                site_name="Sitio Hermosillo Norte",
                group=self.group,
            ).exists()
        )

    def test_assigned_member_sees_job(self):
        self.client.post(
            self.url,
            self.valid_data(),
        )

        self.client.force_login(self.member)

        response = self.client.get(
            reverse("servicios:job_list")
        )

        self.assertEqual(response.status_code, 200)

        self.assertContains(
            response,
            "Sitio Hermosillo Norte",
        )


class GroupJobReassignmentViewTests(TestCase):

    def setUp(self):
        self.admin_user = User.objects.create_user(
            username="admin_reasignacion",
            email="admin_reasignacion@example.com",
            password="Test12345!",
        )

        self.member_a = User.objects.create_user(
            username="tecnico_a",
            email="tecnico_a@example.com",
            password="Test12345!",
        )

        self.member_b = User.objects.create_user(
            username="tecnico_b",
            email="tecnico_b@example.com",
            password="Test12345!",
        )

        self.outsider = User.objects.create_user(
            username="externo_reasignacion",
            email="externo_reasignacion@example.com",
            password="Test12345!",
        )

        self.group = create_group(
            user=self.admin_user,
            name="Cuadrilla de reasignación",
        )

        for member in [self.member_a, self.member_b]:
            GroupMember.objects.create(
                group=self.group,
                user=member,
                role=GroupMember.Role.MEMBER,
            )

        self.template = Template.objects.create(
            owner=self.admin_user,
            name="Plantilla de supervisión",
        )

        TemplatePhoto.objects.create(
            template=self.template,
            position=1,
            title="Fotografía general",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        self.job = create_job(
            user=self.admin_user,
            group=self.group,
            template=self.template,
            assigned_to=self.member_a,
            site_name="Sitio de prueba",
            notes="",
            due_date=None,
        )

        self.list_url = reverse(
            "servicios:group_job_list",
            args=[self.group.pk],
        )

        self.detail_url = reverse(
            "servicios:group_job_detail",
            args=[self.group.pk, self.job.pk],
        )

        self.reassign_url = reverse(
            "servicios:group_job_reassign",
            args=[self.group.pk, self.job.pk],
        )

        self.client.force_login(self.admin_user)

    def reassign_to_b(self):
        return self.client.post(
            self.reassign_url,
            {"assigned_to": str(self.member_b.pk)},
        )

    def test_admin_sees_group_jobs(self):
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sitio de prueba")

    def test_member_cannot_see_admin_list(self):
        self.client.force_login(self.member_a)

        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 404)

    def test_admin_can_see_job_detail(self):
        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fotografía general")
        self.assertContains(response, "tecnico_a")

    def test_admin_can_reassign_job(self):
        response = self.reassign_to_b()

        self.assertRedirects(
            response,
            self.detail_url,
        )

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.assigned_to,
            self.member_b,
        )

    def test_reassignment_updates_history(self):
        self.reassign_to_b()

        self.assertEqual(
            self.job.assignments.count(),
            2,
        )

        previous = self.job.assignments.get(
            assigned_to=self.member_a
        )

        current = self.job.assignments.get(
            assigned_to=self.member_b
        )

        self.assertIsNotNone(previous.ended_at)
        self.assertIsNone(current.ended_at)

    def test_reassignment_preserves_evidence(self):
        slot = self.job.photo_slots.get()

        slot.photo_path = "job_photos/existing.jpg"
        slot.captured_by = self.member_a
        slot.captured_at = timezone.now()

        slot.save(
            update_fields=[
                "photo_path",
                "captured_by",
                "captured_at",
            ]
        )

        self.reassign_to_b()

        slot.refresh_from_db()

        self.assertEqual(
            slot.photo_path.name,
            "job_photos/existing.jpg",
        )
        self.assertEqual(
            slot.captured_by,
            self.member_a,
        )
        self.assertIsNotNone(slot.captured_at)

    def test_completed_job_cannot_be_reassigned(self):
        self.job.status = Job.Status.COMPLETED
        self.job.save(update_fields=["status"])

        response = self.reassign_to_b()

        self.assertEqual(response.status_code, 404)

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.assigned_to,
            self.member_a,
        )

    def test_cannot_reassign_to_outsider(self):
        response = self.client.post(
            self.reassign_url,
            {"assigned_to": str(self.outsider.pk)},
        )

        self.assertEqual(response.status_code, 200)

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.assigned_to,
            self.member_a,
        )

    def test_member_cannot_reassign(self):
        self.client.force_login(self.member_a)

        response = self.reassign_to_b()

        self.assertEqual(response.status_code, 404)

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.assigned_to,
            self.member_a,
        )

    def test_new_assignee_sees_job(self):
        self.reassign_to_b()

        self.client.force_login(self.member_b)

        response = self.client.get(
            reverse("servicios:job_list")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sitio de prueba")


class JobEvidenceTestBase(TestCase):

    def setUp(self):

        # Aislar el almacenamiento de fotografías.
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        media_override = override_settings(
            MEDIA_ROOT=self.temp_dir.name,
        )

        media_override.enable()
        self.addCleanup(media_override.disable)

        # Crear usuarios de prueba.
        self.admin = User.objects.create_user(
            username="admin_evidencias",
            email="admin_evidencias@example.com",
            password="Test12345!",
        )

        self.member = User.objects.create_user(
            username="tecnico_evidencias",
            email="tecnico_evidencias@example.com",
            password="Test12345!",
        )

        self.other_member = User.objects.create_user(
            username="otro_integrante",
            email="otro_integrante@example.com",
            password="Test12345!",
        )

        self.outsider = User.objects.create_user(
            username="usuario_externo",
            email="usuario_externo@example.com",
            password="Test12345!",
        )

        # Crear grupo de trabajo.
        self.group = create_group(
            user=self.admin,
            name="Cuadrilla de evidencias",
        )

        for member in (self.member, self.other_member):
            GroupMember.objects.create(
                group=self.group,
                user=member,
                role=GroupMember.Role.MEMBER,
            )

        # Crear un grupo independiente.
        self.other_group = create_group(
            user=self.outsider,
            name="Cuadrilla externa",
        )

        # Crear plantilla.
        self.template = Template.objects.create(
            owner=self.admin,
            name="Instalación MW",
        )

        # Crear requisitos de las tres etapas.
        TemplatePhoto.objects.create(
            template=self.template,
            position=1,
            title="Vista general",
            stage=TemplatePhoto.Stage.BEFORE,
        )

        TemplatePhoto.objects.create(
            template=self.template,
            position=2,
            title="Montaje de antena",
            stage=TemplatePhoto.Stage.DURING,
        )

        TemplatePhoto.objects.create(
            template=self.template,
            position=3,
            title="Instalación final",
            stage=TemplatePhoto.Stage.AFTER,
        )

        TemplatePhoto.objects.create(
            template=self.template,
            position=4,
            title="Fotografía adicional",
            stage=TemplatePhoto.Stage.AFTER,
            is_required=False,
        )

        # Crear trabajo grupal.
        self.job = create_job(
            user=self.admin,
            template=self.template,
            group=self.group,
            assigned_to=self.member,
            site_name="Sitio Norte",
        )

    def make_image(
        self,
        name="foto.png",
        color="blue",
    ):

        buffer = io.BytesIO()

        Image.new(
            "RGB",
            (20, 20),
            color=color,
        ).save(buffer, format="PNG")

        return SimpleUploadedFile(
            name,
            buffer.getvalue(),
            content_type="image/png",
        )

    def capture_photo(
        self,
        position=1,
        color="blue",
        job=None,
        user=None,
    ):

        job = job or self.job
        user = user or self.member

        slot = job.photo_slots.get(
            position=position,
        )

        photo = self.make_image(
            name=f"foto_{position}.png",
            color=color,
        )

        original_bytes = photo.read()
        photo.seek(0)

        capture_job_photo(
            slot=slot,
            user=user,
            photo=photo,
        )

        return original_bytes

    def read_evidence_zip(self, user, job=None):

        job = job or self.job

        zip_buffer, filename = generate_job_evidence_zip(
            job=job,
            user=user,
        )

        with zip_buffer:
            with ZipFile(zip_buffer, mode="r") as archive:

                self.assertIsNone(archive.testzip())

                files = {
                    name: archive.read(name)
                    for name in archive.namelist()
                }

        return filename, files


class JobEvidenceDownloadTests(JobEvidenceTestBase):
    def test_individual_owner_can_download(self):

        job = create_job(
            user=self.admin,
            template=self.template,
            site_name="Sitio individual",
        )

        self.capture_photo(
            job=job,
            user=self.admin,
        )

        filename, files = self.read_evidence_zip(
            user=self.admin,
            job=job,
        )

        self.assertTrue(filename.endswith(".zip"))
        self.assertEqual(len(files), 1)

    def test_assigned_member_can_download(self):

        self.capture_photo()

        filename, files = self.read_evidence_zip(
            user=self.member,
        )

        self.assertTrue(filename.endswith(".zip"))
        self.assertEqual(len(files), 1)

    def test_group_admin_can_download(self):

        self.capture_photo()

        filename, files = self.read_evidence_zip(
            user=self.admin,
        )

        self.assertTrue(filename.endswith(".zip"))
        self.assertEqual(len(files), 1)

    def test_other_member_cannot_download(self):

        self.capture_photo()

        with self.assertRaises(PermissionDenied):
            generate_job_evidence_zip(
                job=self.job,
                user=self.other_member,
            )

    def test_external_admin_cannot_download(self):

        self.capture_photo()

        with self.assertRaises(PermissionDenied):
            generate_job_evidence_zip(
                job=self.job,
                user=self.outsider,
            )

    def test_other_user_cannot_download_individual_job(self):

        job = create_job(
            user=self.admin,
            template=self.template,
            site_name="Sitio privado",
        )

        self.capture_photo(
            job=job,
            user=self.admin,
        )

        with self.assertRaises(PermissionDenied):
            generate_job_evidence_zip(
                job=job,
                user=self.member,
            )

    def test_anonymous_user_cannot_download(self):

        self.capture_photo()

        with self.assertRaises(PermissionDenied):
            generate_job_evidence_zip(
                job=self.job,
                user=AnonymousUser(),
            )

    def test_cannot_download_empty_job(self):

        with self.assertRaises(ValidationError):
            generate_job_evidence_zip(
                job=self.job,
                user=self.member,
            )

    def test_download_partial_evidence(self):

        self.capture_photo(position=1)
        self.capture_photo(position=3)

        filename, files = self.read_evidence_zip(
            user=self.member,
        )

        self.assertEqual(len(files), 2)

        self.assertIn(
            "01_Antes/01_vista-general.png",
            files,
        )

        self.assertIn(
            "03_Despues/03_instalacion-final.png",
            files,
        )

        self.assertNotIn(
            "02_Durante/02_montaje-de-antena.png",
            files,
        )

    def test_zip_organizes_photos_by_stage(self):

        for position in (1, 2, 3, 4):
            self.capture_photo(position=position)

        filename, files = self.read_evidence_zip(
            user=self.member,
        )

        expected_files = {
            "01_Antes/01_vista-general.png",
            "02_Durante/02_montaje-de-antena.png",
            "03_Despues/03_instalacion-final.png",
            "03_Despues/04_fotografia-adicional.png",
        }

        self.assertEqual(
            set(files),
            expected_files,
        )

    def test_zip_uses_safe_filenames(self):

        slot = self.job.photo_slots.get(position=1)

        slot.title = "../../Conexión eléctrica: Área #1"
        slot.save(update_fields=["title"])

        self.capture_photo(position=1)

        filename, files = self.read_evidence_zip(
            user=self.member,
        )

        self.assertIn(
            "01_Antes/01_conexion-electrica-area-1.png",
            files,
        )

        self.assertNotIn("..", filename)
        self.assertNotIn("/", filename)
        self.assertNotIn("\\", filename)

        self.assertEqual(len(files), 1)

    def test_zip_contains_only_latest_photo(self):

        original_bytes = self.capture_photo(
            position=1,
            color="blue",
        )

        slot = self.job.photo_slots.get(position=1)

        old_name = slot.photo_path.name
        storage = slot.photo_path.storage

        with self.captureOnCommitCallbacks(execute=True):

            replacement_bytes = self.capture_photo(
                position=1,
                color="red",
            )

        filename, files = self.read_evidence_zip(
            user=self.member,
        )

        archived_bytes = files[
            "01_Antes/01_vista-general.png"
        ]

        self.assertEqual(len(files), 1)

        self.assertEqual(
            archived_bytes,
            replacement_bytes,
        )

        self.assertNotEqual(
            archived_bytes,
            original_bytes,
        )

        self.assertFalse(storage.exists(old_name))

    def test_zip_preserves_original_image_bytes(self):

        original_bytes = self.capture_photo(
            position=1,
        )

        filename, files = self.read_evidence_zip(
            user=self.member,
        )

        archived_bytes = files[
            "01_Antes/01_vista-general.png"
        ]

        self.assertEqual(
            archived_bytes,
            original_bytes,
        )

        with Image.open(
            io.BytesIO(archived_bytes)
        ) as image:

            self.assertEqual(image.size, (20, 20))
            self.assertEqual(image.format, "PNG")

    def test_completed_job_can_be_downloaded(self):

        for position in (1, 2, 3):
            self.capture_photo(position=position)

        complete_job(
            job=self.job,
            user=self.member,
        )

        self.job.refresh_from_db()

        self.assertEqual(
            self.job.status,
            Job.Status.COMPLETED,
        )

        for user in (self.member, self.admin):

            with self.subTest(user=user.username):

                filename, files = self.read_evidence_zip(
                    user=user,
                )

                self.assertEqual(len(files), 3)

    def test_missing_image_raises_validation_error(self):

        self.capture_photo(position=1)
        self.capture_photo(position=2)

        slot = self.job.photo_slots.get(position=2)

        slot.photo_path.storage.delete(
            slot.photo_path.name,
        )

        with self.assertRaises(ValidationError):
            generate_job_evidence_zip(
                job=self.job,
                user=self.member,
            )

    def test_reassignment_updates_download_permissions(self):

        original_bytes = self.capture_photo()

        reassign_job(
            job=self.job,
            user=self.admin,
            new_assignee=self.other_member,
        )

        # El responsable anterior pierde el acceso.
        with self.assertRaises(PermissionDenied):
            generate_job_evidence_zip(
                job=self.job,
                user=self.member,
            )

        # El nuevo responsable conserva las evidencias.
        filename, files = self.read_evidence_zip(
            user=self.other_member,
        )

        self.assertEqual(
            files["01_Antes/01_vista-general.png"],
            original_bytes,
        )

        # El administrador conserva sus permisos.
        self.job.refresh_from_db()

        self.assertTrue(
            can_download_job_evidence(
                job=self.job,
                user=self.admin,
            )
        )

    def test_download_does_not_modify_job(self):

        self.capture_photo(position=1)

        self.job.refresh_from_db()

        original_job = Job.objects.filter(
            pk=self.job.pk,
        ).values().get()

        original_slots = list(
            self.job.photo_slots
            .order_by("position")
            .values()
        )

        original_assignments = list(
            self.job.assignments
            .order_by("assigned_at")
            .values()
        )

        self.read_evidence_zip(
            user=self.member,
        )

        self.assertEqual(
            Job.objects.filter(
                pk=self.job.pk,
            ).values().get(),
            original_job,
        )

        self.assertEqual(
            list(
                self.job.photo_slots
                .order_by("position")
                .values()
            ),
            original_slots,
        )

        self.assertEqual(
            list(
                self.job.assignments
                .order_by("assigned_at")
                .values()
            ),
            original_assignments,
        )


class JobEvidenceViewTests(JobEvidenceTestBase):

    def setUp(self):

        super().setUp()

        self.url = reverse(
            "servicios:job_evidence_download",
            args=[self.job.pk],
        )

        self.detail_url = reverse(
            "servicios:job_detail",
            args=[self.job.pk],
        )

        self.group_detail_url = reverse(
            "servicios:group_job_detail",
            args=[self.group.pk, self.job.pk],
        )

        self.client.force_login(self.member)

    def assert_zip_response(self, response):

        self.assertEqual(response.status_code, 200)

        self.assertEqual(
            response["Content-Type"],
            "application/zip",
        )

        self.assertTrue(response.streaming)

        self.assertIn(
            "attachment",
            response["Content-Disposition"],
        )

        self.assertIn(
            ".zip",
            response["Content-Disposition"],
        )

        self.assertIn(
            "no-store",
            response["Cache-Control"],
        )

        try:
            content = b"".join(
                response.streaming_content
            )
        finally:
            response.close()

        with ZipFile(io.BytesIO(content)) as archive:

            self.assertIsNone(archive.testzip())

            return {
                name: archive.read(name)
                for name in archive.namelist()
            }

    def test_assigned_member_can_download_zip(self):

        original_bytes = self.capture_photo()

        response = self.client.get(self.url)

        files = self.assert_zip_response(response)

        self.assertEqual(
            files,
            {
                "01_Antes/01_vista-general.png":
                    original_bytes,
            },
        )

    def test_group_admin_can_download_zip(self):

        original_bytes = self.capture_photo()

        self.client.force_login(self.admin)

        response = self.client.get(self.url)

        files = self.assert_zip_response(response)

        self.assertEqual(
            files["01_Antes/01_vista-general.png"],
            original_bytes,
        )

    def test_individual_owner_can_download_zip(self):

        job = create_job(
            user=self.admin,
            template=self.template,
            site_name="Sitio individual",
        )

        original_bytes = self.capture_photo(
            job=job,
            user=self.admin,
        )

        self.client.force_login(self.admin)

        response = self.client.get(
            reverse(
                "servicios:job_evidence_download",
                args=[job.pk],
            )
        )

        files = self.assert_zip_response(response)

        self.assertEqual(
            files["01_Antes/01_vista-general.png"],
            original_bytes,
        )

    def test_other_member_cannot_download(self):

        self.capture_photo()

        self.client.force_login(
            self.other_member
        )

        response = self.client.get(self.url)

        self.assertEqual(
            response.status_code,
            404,
        )

    def test_external_admin_cannot_download(self):

        self.capture_photo()

        self.client.force_login(
            self.outsider
        )

        response = self.client.get(self.url)

        self.assertEqual(
            response.status_code,
            404,
        )

    def test_download_requires_login(self):

        self.capture_photo()

        self.client.logout()

        response = self.client.get(self.url)

        self.assertEqual(
            response.status_code,
            302,
        )

        self.assertIn(
            "next=",
            response.url,
        )

    def test_nonexistent_job_returns_404(self):

        response = self.client.get(
            reverse(
                "servicios:job_evidence_download",
                args=[uuid.uuid4()],
            )
        )

        self.assertEqual(
            response.status_code,
            404,
        )

    def test_download_rejects_post(self):

        self.capture_photo()

        response = self.client.post(self.url)

        self.assertEqual(
            response.status_code,
            405,
        )

    def test_empty_job_redirects_member(self):

        response = self.client.get(
            self.url,
            follow=True,
        )

        self.assertRedirects(
            response,
            self.detail_url,
        )

        self.assertContains(
            response,
            "El trabajo no contiene evidencias "
            "para descargar.",
        )

    def test_empty_job_redirects_admin(self):

        self.client.force_login(self.admin)

        response = self.client.get(
            self.url,
            follow=True,
        )

        self.assertRedirects(
            response,
            self.group_detail_url,
        )

        self.assertContains(
            response,
            "El trabajo no contiene evidencias "
            "para descargar.",
        )

    def test_missing_photo_redirects_with_error(self):

        self.capture_photo()

        slot = self.job.photo_slots.get(
            position=1,
        )

        slot.photo_path.storage.delete(
            slot.photo_path.name,
        )

        response = self.client.get(
            self.url,
            follow=True,
        )

        self.assertRedirects(
            response,
            self.detail_url,
        )

        self.assertContains(
            response,
            "Una de las evidencias no está "
            "disponible",
        )

    def test_reassignment_updates_http_access(self):

        original_bytes = self.capture_photo()

        reassign_job(
            job=self.job,
            user=self.admin,
            new_assignee=self.other_member,
        )

        # Responsable anterior.
        response = self.client.get(self.url)

        self.assertEqual(
            response.status_code,
            404,
        )

        # Nuevo responsable.
        self.client.force_login(
            self.other_member
        )

        response = self.client.get(self.url)

        files = self.assert_zip_response(response)

        self.assertEqual(
            files["01_Antes/01_vista-general.png"],
            original_bytes,
        )

        # Administrador del grupo.
        self.client.force_login(self.admin)

        response = self.client.get(self.url)

        files = self.assert_zip_response(response)

        self.assertEqual(
            files["01_Antes/01_vista-general.png"],
            original_bytes,
        )


class JobEvidenceInterfaceTests(JobEvidenceTestBase):

    def setUp(self):

        super().setUp()

        self.download_url = reverse(
            "servicios:job_evidence_download",
            args=[self.job.pk],
        )

        self.detail_url = reverse(
            "servicios:job_detail",
            args=[self.job.pk],
        )

        self.group_detail_url = reverse(
            "servicios:group_job_detail",
            args=[self.group.pk, self.job.pk],
        )

    def assert_download_enabled(self, response):

        self.assertEqual(response.status_code, 200)

        self.assertContains(
            response,
            'id="evidence-download-link"',
        )

        self.assertContains(
            response,
            f'href="{self.download_url}"',
        )

        self.assertNotContains(
            response,
            'id="evidence-download-disabled"',
        )

    def assert_download_disabled(self, response):

        self.assertEqual(response.status_code, 200)

        self.assertContains(
            response,
            """
            <button
                id="evidence-download-disabled"
                class="evidence-download-button"
                type="button"
                disabled
            >
                Descargar evidencias (.zip)
            </button>
            """,
            html=True,
        )

        self.assertNotContains(
            response,
            f'href="{self.download_url}"',
        )

        self.assertContains(
            response,
            "Aún no existen fotografías para descargar.",
        )

    def test_member_download_disabled_without_photos(self):

        self.client.force_login(self.member)

        response = self.client.get(self.detail_url)

        self.assertEqual(
            response.context["evidence_total"],
            4,
        )

        self.assertEqual(
            response.context["evidence_captured"],
            0,
        )

        self.assert_download_disabled(response)

    def test_admin_download_disabled_without_photos(self):

        self.client.force_login(self.admin)

        response = self.client.get(
            self.group_detail_url,
        )

        self.assertEqual(
            response.context["evidence_total"],
            4,
        )

        self.assertEqual(
            response.context["evidence_captured"],
            0,
        )

        self.assert_download_disabled(response)

    def test_member_download_includes_optional_photos(self):

        self.capture_photo(position=1)
        self.capture_photo(position=4)

        self.client.force_login(self.member)

        response = self.client.get(self.detail_url)

        self.assertEqual(
            response.context["evidence_total"],
            4,
        )

        self.assertEqual(
            response.context["evidence_captured"],
            2,
        )

        self.assertEqual(
            response.context["required_total"],
            3,
        )

        self.assertEqual(
            response.context["required_captured"],
            1,
        )

        self.assertEqual(
            response.context["progress"],
            33,
        )

        self.assertContains(
            response,
            "<strong>2 de 4</strong>",
            html=True,
        )

        self.assert_download_enabled(response)

    def test_admin_download_includes_optional_photos(self):

        self.capture_photo(position=1)
        self.capture_photo(position=4)

        self.client.force_login(self.admin)

        response = self.client.get(
            self.group_detail_url,
        )

        self.assertEqual(
            response.context["evidence_total"],
            4,
        )

        self.assertEqual(
            response.context["evidence_captured"],
            2,
        )

        self.assertContains(
            response,
            "<strong>2 de 4</strong>",
            html=True,
        )

        self.assert_download_enabled(response)

    def test_member_download_enabled_after_completion(self):

        for position in (1, 2, 3):
            self.capture_photo(position=position)

        complete_job(
            job=self.job,
            user=self.member,
        )

        self.client.force_login(self.member)

        response = self.client.get(self.detail_url)

        self.assertEqual(
            response.context["job"].status,
            Job.Status.COMPLETED,
        )

        self.assertEqual(
            response.context["evidence_captured"],
            3,
        )

        self.assertEqual(
            response.context["progress"],
            100,
        )

        self.assert_download_enabled(response)

    def test_admin_download_enabled_after_completion(self):

        for position in (1, 2, 3):
            self.capture_photo(position=position)

        complete_job(
            job=self.job,
            user=self.member,
        )

        self.client.force_login(self.admin)

        response = self.client.get(
            self.group_detail_url,
        )

        self.assertEqual(
            response.context["job"].status,
            Job.Status.COMPLETED,
        )

        self.assertEqual(
            response.context["evidence_captured"],
            3,
        )

        self.assert_download_enabled(response)
