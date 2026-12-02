"""Verify that task polling refreshes saved results without reloading the list."""

import uuid

import pytest
from django.urls import reverse

from cross_dock.models import CrossDockTask


@pytest.mark.parametrize(
    ("status", "label", "polls", "progress"),
    [
        ("PENDING", "Pending", True, "10%"),
        ("RUNNING", "Running", True, "50%"),
        ("SUCCESS", "Success", False, "100%"),
        ("FAILURE", "Failed", False, "100%"),
    ],
)
def test_task_row_polls_only_while_active(client, authenticated_user, status, label, polls, progress):
    task = CrossDockTask.objects.create(status=status, user=authenticated_user, filename="report.xlsx")

    listing = client.get(reverse("cross_dock:task_list"))
    content = listing.content.decode()
    assert "datastar@v1.0.2" in content
    assert "location.reload" not in content
    assert ("data-on-interval__duration.5s" in content) is polls

    response = client.get(reverse("cross_dock:task_status", args=[task.id]))
    patch = b"".join(response.streaming_content).decode()

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "text/event-stream"
    assert response.headers["Cache-Control"] == "no-cache"
    assert response.headers["X-Accel-Buffering"] == "no"
    assert patch.count("event: datastar-patch-elements") == 1
    assert f'id="cross-dock-task-{task.id}"' in patch
    assert label in patch
    assert f"width: {progress}" in patch
    assert ("data-on-interval__duration.5s" in patch) is polls
    assert "<html" not in patch
    assert "location.reload" not in patch


def test_poll_reflects_completion_and_download_for_original_task(client, authenticated_user):
    task = CrossDockTask.objects.create(status="RUNNING", user=authenticated_user, filename="original.xlsx")
    initial = client.get(reverse("cross_dock:task_list"))
    assert "data-on-interval__duration.5s" in initial.content.decode()
    task.mark_as_success("/media/exports/result.xlsx")
    newer_task = CrossDockTask.objects.create(user=authenticated_user, filename="newer.xlsx")

    response = client.get(reverse("cross_dock:task_status", args=[task.id]))
    patch = b"".join(response.streaming_content).decode()

    assert "Success" in patch
    assert 'href="/media/exports/result.xlsx"' in patch
    assert task.execution_time in patch
    assert "data-on-interval" not in patch
    assert "Остановить" not in patch
    assert str(newer_task.id) not in patch
    task.refresh_from_db()
    assert task.status == "SUCCESS"


def test_failed_task_patch_updates_actions_without_download(client, authenticated_user):
    task = CrossDockTask.objects.create(status="RUNNING", user=authenticated_user)
    task.mark_as_failed("Report generation failed")

    response = client.get(reverse("cross_dock:task_status", args=[task.id]))
    patch = b"".join(response.streaming_content).decode()

    assert "Failed" in patch
    assert "Перезапустить" in patch
    assert "Остановить" not in patch
    assert "Download" not in patch
    assert "data-on-interval" not in patch


def test_task_status_requires_authentication(client, user):
    task = CrossDockTask.objects.create(user=user)

    response = client.get(reverse("cross_dock:task_status", args=[task.id]))

    assert response.status_code == 302
    assert "login" in response.url


def test_task_status_rejects_missing_tasks_and_post(client, authenticated_user):
    url = reverse("cross_dock:task_status", args=[uuid.uuid4()])

    assert client.get(url).status_code == 404
    assert client.post(url).status_code == 405


def test_page_two_polls_its_own_tasks(client, authenticated_user):
    tasks = [CrossDockTask.objects.create(user=authenticated_user) for _ in range(11)]

    response = client.get(reverse("cross_dock:task_list"), {"page": 2})
    content = response.content.decode()

    assert reverse("cross_dock:task_status", args=[tasks[0].id]) in content
    assert reverse("cross_dock:task_status", args=[tasks[-1].id]) not in content


def test_empty_task_list_does_not_poll(client, authenticated_user):
    response = client.get(reverse("cross_dock:task_list"))

    assert "data-on-interval" not in response.content.decode()
