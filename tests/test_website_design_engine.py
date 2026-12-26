import unittest

from website_design_engine import (
    extract_site_route_manifest,
    render_blueprint_site_page,
    render_designed_website,
    website_quality_audit,
)


class WebsiteDesignEngineTests(unittest.TestCase):
    def test_renders_distinct_blueprint_pages_and_real_routes(self):
        data = {
            "title": "SMM Connect",
            "desc": "Social media management, content creation and creative production for growing brands.",
            "type": "agency",
            "headline": "Make your brand impossible to ignore.",
            "primary_goal": "Help businesses build consistent social presence.",
            "design_style": "creative",
            "design_system": {
                "layout": "editorial",
                "palette": {"accent": "#176B55", "background": "#F5F1E8", "text": "#202522"},
                "heading_font": "serif",
                "body_font": "sans",
            },
            "pages": [
                {
                    "name": "Home",
                    "purpose": "Introduce the creative studio.",
                    "content_blocks": [
                        {"heading": "Creative work with a clear purpose", "body": "Strategy, content and visual production.", "layout": "callout"},
                    ],
                },
                {
                    "name": "Services",
                    "purpose": "Explore the studio's services.",
                    "content_blocks": [
                        {"heading": "Social media management", "body": "Planning, publishing and community support.", "layout": "feature_list"},
                        {"heading": "Content production", "body": "Design and video editing for campaigns.", "layout": "image_text", "image_brief": "Studio content production"},
                    ],
                },
                {
                    "name": "About",
                    "purpose": "Learn about the studio.",
                    "content_blocks": [
                        {"heading": "How we work", "body": "A collaborative process.", "layout": "process"},
                    ],
                },
            ],
            "contact_details": {"email": "hello@example.com"},
        }
        html = render_designed_website(data)
        manifest = extract_site_route_manifest(html)
        self.assertEqual([p["slug"] for p in manifest], ["home", "services", "about", "contact"])
        self.assertIn("Creative work with a clear purpose", html)
        self.assertIn("Social media management", html)
        self.assertIn('data-page-slug="about"', html)
        self.assertIn('href="/apps/__SITE_ID__/services"', html)
        services = render_blueprint_site_page(html, "app_test123", "services", "https://example.com/apps/app_test123/services")
        self.assertIn('data-current-page="services"', services)
        self.assertIn('data-page-slug="services"', services)
        self.assertIn("/apps/app_test123/about", services)
        self.assertIn("<title>Services | SMM Connect</title>", services)
        self.assertNotIn("__SITE_ID__", services)

    def test_layout_art_direction_changes_by_design_system(self):
        base = {
            "title": "A Brand",
            "desc": "A clear description.",
            "pages": [{"name": "Home", "purpose": "Welcome"}],
        }
        editorial = render_designed_website({**base, "design_system": {"layout": "editorial"}})
        immersive = render_designed_website({**base, "design_system": {"layout": "immersive"}})
        self.assertIn('data-layout="editorial"', editorial)
        self.assertIn('data-layout="immersive"', immersive)
        self.assertNotEqual(editorial, immersive)

    def test_does_not_insert_unrelated_stock_images_or_repeated_images(self):
        html = render_designed_website({
            "title": "SMM Connect",
            "desc": "Social media management and video editing.",
            "pages": [{"name": "Home", "content_blocks": [
                {"heading": "Strategy", "body": "Social strategy.", "layout": "text"},
                {"heading": "Production", "body": "Video production.", "layout": "text"},
            ]}],
        })
        self.assertNotIn("images.unsplash.com", html)
        self.assertNotIn("<img ", html)
        self.assertNotIn('class="hero-art"', html)

    def test_distinct_section_images_are_not_reused(self):
        html = render_designed_website({
            "title": "Demo Studio",
            "desc": "A creative studio.",
            "images": [
                "https://cdn.example.com/hero.jpg",
                "https://cdn.example.com/strategy.jpg",
                "https://cdn.example.com/production.jpg",
            ],
            "pages": [{
                "name": "Home",
                "content_blocks": [
                    {"heading": "Strategy", "body": "Plan.", "layout": "image_text", "image_brief": "Strategy"},
                    {"heading": "Production", "body": "Create.", "layout": "image_text", "image_brief": "Production"},
                ],
            }],
        })
        self.assertEqual(html.count("https://cdn.example.com/hero.jpg"), 1)
        self.assertEqual(html.count("https://cdn.example.com/strategy.jpg"), 1)
        self.assertEqual(html.count("https://cdn.example.com/production.jpg"), 1)

    def test_only_verified_contact_destinations_are_rendered(self):
        html = render_designed_website({
            "title": "Demo",
            "desc": "Demo description.",
            "contact_details": {
                "email": "hello@example.com",
                "phone": "not a phone",
                "social_links": ["javascript:alert(1)", "https://example.com"],
            },
            "pages": [{"name": "Home"}],
        })
        self.assertIn("mailto:hello@example.com", html)
        self.assertIn('href="https://example.com"', html)
        self.assertNotIn("javascript:", html)
        self.assertNotIn("tel:not", html)

    def test_selected_logo_favicon_and_owner_background_are_preserved(self):
        html = render_designed_website({
            "title": "Brand House",
            "desc": "A brand identity studio.",
            "logo_image": "data:image/png;base64,QUJD",
            "favicon_image": "data:image/png;base64,REVG",
            "background_image": "data:image/jpeg;base64,R0hJ",
            "pages": [{"name": "Home"}],
        })
        self.assertIn('src="data:image/png;base64,QUJD"', html)
        self.assertIn('href="data:image/png;base64,REVG"', html)
        self.assertIn('src="data:image/jpeg;base64,R0hJ"', html)
        self.assertIn('class="footer-brand"', html)

    def test_quality_gate_rejects_missing_hero_and_empty_pages(self):
        data = {
            "title": "SMM Connect",
            "desc": "Social media strategy and creative services for brands.",
            "type": "agency",
            "pages": [
                {"name": "Home"},
                {"name": "Services"},
                {"name": "About"},
            ],
        }
        report = website_quality_audit(render_designed_website(data), data)
        self.assertFalse(report["passed"])
        joined = " ".join(report["issues"]).lower()
        self.assertIn("hero image is required", joined)
        self.assertIn("why choose us", joined)
        self.assertIn("services", joined)
        self.assertIn("about", joined)
        self.assertIn("contact", joined)

    def test_quality_gate_rejects_placeholder_copy_and_heading_only_sections(self):
        data = {
            "title": "Demo",
            "desc": "A real business description for a creative studio.",
            "type": "agency",
            "images": ["https://cdn.example.com/hero.jpg"],
            "pages": [
                {"name": "Home"},
                {"name": "Services", "content_blocks": [{"heading": "Our services", "body": "", "items": []}]},
                {"name": "About", "content_blocks": [{"heading": "About us", "body": "", "items": []}]},
            ],
            "about_text": "",
            "contact_details": {"email": "hello@example.com"},
        }
        report = website_quality_audit(render_designed_website(data), data)
        self.assertFalse(report["passed"])
        self.assertTrue(any("Services" in issue for issue in report["issues"]))
        self.assertTrue(any("About" in issue for issue in report["issues"]))

    def test_quality_audit_discloses_missing_real_integrations(self):
        data = {
            "title": "Demo",
            "desc": "Demo description.",
            "pages": [{"name": "Home"}],
            "forms_requested": True,
            "features": [{"name": "Customer login and checkout", "kind": "integration"}],
        }
        report = website_quality_audit(render_designed_website(data), data)
        self.assertTrue(any("form-submission endpoint" in issue for issue in report["issues"]))
        self.assertTrue(any("checkout" in warning.lower() for warning in report["warnings"]))

    def test_quality_audit_checks_pages_and_mobile_navigation(self):
        data = {
            "title": "Demo",
            "desc": "Demo description.",
            "pages": [
                {"name": "Home"},
                {"name": "Services", "content_blocks": [{"heading": "Our services", "body": "A detailed service overview.", "layout": "text"}]},
                {"name": "About", "content_blocks": [{"heading": "Our approach", "body": "A clear description of the team and approach.", "layout": "text"}]},
            ],
            "about_text": "A clear description of the organisation and its approach.",
            "contact_details": {"email": "hello@example.com"},
        }
        html = render_designed_website(data)
        report = website_quality_audit(html, data)
        self.assertTrue(report["passed"], report["issues"])
        self.assertTrue(any("hero image" in warning for warning in report["warnings"]))
        broken = html.replace('aria-label="Main navigation"', 'aria-label="Navigation"')
        report = website_quality_audit(broken, data)
        self.assertFalse(report["passed"])
        self.assertTrue(any("navigation" in issue.lower() for issue in report["issues"]))


if __name__ == "__main__":
    unittest.main()
