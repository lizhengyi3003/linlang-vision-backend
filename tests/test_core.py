import io
import unittest
from unittest.mock import patch

import numpy as np
from fastapi import HTTPException
from PIL import Image

from backend.objects import object_results
from backend.runtime import Runtime
from backend.security import Actor, authorize
from backend.vision import Face, GalleryEntry, InvalidImage, decode, match, results


class ImageTests(unittest.TestCase):
    def test_png_reference_and_jpeg_frame(self):
        for image_format, frame in (("PNG", False), ("JPEG", True)):
            with self.subTest(image_format=image_format):
                buffer = io.BytesIO()
                Image.new("RGB", (64, 80)).save(buffer, format=image_format)
                self.assertEqual(decode(buffer.getvalue(), frame=frame).shape, (80, 64, 3))

    def test_invalid_bytes_dimensions_and_frame_format(self):
        with self.assertRaises(InvalidImage):
            decode(b"not an image")
        for image_format, size, frame in (("JPEG", (63, 80), False), ("PNG", (64, 80), True)):
            with self.subTest(image_format=image_format, size=size, frame=frame):
                buffer = io.BytesIO()
                Image.new("RGB", size).save(buffer, format=image_format)
                with self.assertRaises(InvalidImage):
                    decode(buffer.getvalue(), frame=frame)


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.region = Face((0, 0, 64, 64), vector=np.array([1.0, 0.0]))
        self.entry = GalleryEntry("one", "T01", "Fixture", 2, np.array([[0.0, 1.0], [1.0, 0.0]]))

    def test_rejected_face_and_empty_gallery(self):
        self.assertEqual(results([], [], 0.75)[0]["status"], "no_face")
        self.assertEqual(match(self.region, [])["status"], "empty_gallery")
        self.assertEqual(match(Face(self.region.box, reason="blur"), [self.entry])["status"], "blur")

    def test_threshold_and_ambiguous_candidates(self):
        weaker = GalleryEntry("two", "T02", "Other", 1, np.array([[0.5, np.sqrt(0.75)]]))
        self.assertEqual(match(self.region, [weaker], threshold=0.75)["status"], "below_threshold")
        twin = GalleryEntry("two", "T02", "Other", 1, np.array([[1.0, 0.0]]))
        self.assertEqual(match(self.region, [self.entry, twin])["status"], "ambiguous")
        result = match(self.region, [weaker, self.entry], threshold=1.0)
        self.assertEqual((result["status"], result["code"], result["revision"]), ("candidate", "T01", 2))

    def test_object_candidate_deduplicated_and_generic_detection_preserved(self):
        generic = Face((64, 0, 128, 64), detector_label="公交车")
        detected = object_results([self.region, self.region, generic], [self.entry])
        self.assertEqual([item["status"] for item in detected], ["candidate", "object_detected"])
        self.assertNotIn("subject_id", detected[1])
        self.assertEqual(object_results([], [])[0]["status"], "no_object")
        unmatched = object_results([self.region], [])[0]
        self.assertEqual(unmatched["status"], "empty_gallery")
        self.assertNotIn("box", unmatched)


class CameraRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Runtime()
        self.addCleanup(self.runtime.executor.shutdown)
        checkpoint = patch.object(self.runtime, "checkpoint")
        self.checkpoint = checkpoint.start()
        self.addCleanup(checkpoint.stop)

    def test_exclusive_publisher_and_latest_frame(self):
        publisher = object()
        other = object()
        self.assertTrue(self.runtime.acquire(publisher))
        self.assertFalse(self.runtime.acquire(other))
        self.runtime.accept(publisher, b"first")
        self.runtime.accept(publisher, b"latest")
        self.assertEqual(self.runtime.pending[:2], (publisher, b"latest"))
        self.assertEqual((self.runtime.received, self.runtime.dropped), (2, 1))
        self.runtime.release(other)
        self.assertIs(self.runtime.publisher, publisher)
        self.runtime.release(publisher)
        self.assertIsNone(self.runtime.pending)
        self.assertEqual(self.runtime.camera_state, "offline")

    def test_mode_change_clears_candidates_and_ignores_repeated_selection(self):
        self.runtime.hits.append({("one", 2)})
        self.runtime.faces = [{"status": "candidate"}]
        self.runtime.set_mode("object")
        self.runtime.set_mode("object")
        self.assertEqual(self.runtime.mode_version, 1)
        self.assertFalse(self.runtime.hits)
        self.assertFalse(self.runtime.faces)
        self.checkpoint.assert_called_once_with("mode_changed")


class PermissionTests(unittest.TestCase):
    def test_all_permissions_required_and_status_distinguishes_missing_login(self):
        viewer = Actor("one", "viewer", "Viewer", "viewer", frozenset({"alerts.read"}), "session")
        self.assertIs(authorize(viewer, "alerts.read"), viewer)
        for actor, expected in ((None, 401), (viewer, 403)):
            with self.subTest(status=expected), self.assertRaises(HTTPException) as error:
                authorize(actor, "alerts.read", "alerts.review")
            self.assertEqual(error.exception.status_code, expected)
