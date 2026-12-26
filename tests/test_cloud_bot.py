import unittest
from unittest.mock import patch

import cloud_bot


class EditPreviewDraftCleanupTests(unittest.TestCase):
    def setUp(self):
        self.original = dict(cloud_bot.EDIT_PREVIEW_DRAFTS)
        cloud_bot.EDIT_PREVIEW_DRAFTS.clear()

    def tearDown(self):
        cloud_bot.EDIT_PREVIEW_DRAFTS.clear()
        cloud_bot.EDIT_PREVIEW_DRAFTS.update(self.original)

    def test_prune_removes_expired_but_keeps_active_saving_draft(self):
        cloud_bot.EDIT_PREVIEW_DRAFTS.update({
            "expired": {"expires_at": 10, "saving": False},
            "active": {"expires_at": 50, "saving": False},
            "saving": {"expires_at": 5, "saving": True},
        })
        cloud_bot.prune_edit_preview_drafts(now=20)
        self.assertNotIn("expired", cloud_bot.EDIT_PREVIEW_DRAFTS)
        self.assertIn("active", cloud_bot.EDIT_PREVIEW_DRAFTS)
        self.assertIn("saving", cloud_bot.EDIT_PREVIEW_DRAFTS)

    def test_prune_caps_oldest_non_saving_drafts(self):
        cloud_bot.EDIT_PREVIEW_DRAFTS.update({
            f"draft-{i}": {"expires_at": i, "saving": False} for i in range(5)
        })
        cloud_bot.prune_edit_preview_drafts(now=0, max_entries=3)
        self.assertEqual(len(cloud_bot.EDIT_PREVIEW_DRAFTS), 3)
        self.assertNotIn("draft-0", cloud_bot.EDIT_PREVIEW_DRAFTS)
        self.assertNotIn("draft-1", cloud_bot.EDIT_PREVIEW_DRAFTS)


class TelegramOwnerCommandAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_owner_cannot_start_builder(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(reply_text=AsyncMock(), text="emerald")
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_message=message,
        )
        context = SimpleNamespace(user_data={})
        with patch.object(cloud_bot, "is_telegram_user_allowed", return_value=False):
            result = await cloud_bot.build_start(update, context)
        self.assertEqual(result, cloud_bot.ConversationHandler.END)
        message.reply_text.assert_awaited_once()
        self.assertFalse(context.user_data)

    async def test_non_owner_cannot_view_saved_apps(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(reply_text=AsyncMock(), text="emerald")
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_message=message,
        )
        with patch.object(cloud_bot, "is_telegram_owner", return_value=False), patch.object(cloud_bot, "load_saved_projects") as load_projects:
            await cloud_bot.tg_myapps(update, SimpleNamespace())
        message.reply_text.assert_awaited_once()
        load_projects.assert_not_called()

    async def test_non_owner_cannot_edit_saved_apps(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(reply_text=AsyncMock(), text="emerald")
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_message=message,
        )
        with patch.object(cloud_bot, "is_telegram_owner", return_value=False), patch.object(cloud_bot, "load_saved_projects") as load_projects:
            await cloud_bot.tg_edit(update, SimpleNamespace(args=[]))
        message.reply_text.assert_awaited_once()
        load_projects.assert_not_called()


class GuidedWebsiteDetailsTests(unittest.IsolatedAsyncioTestCase):
    async def test_guided_about_and_contact_details_are_saved_without_invention(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(
            text="About: We design thoughtful spaces.\nEmail: hello@example.com\nPhone/WhatsApp: +234 801 234 5678\nAddress: 12 Example Road\nSocial links: https://instagram.com/example",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_message=message,
        )
        context = SimpleNamespace(user_data={"build_data": {"title": "Example Studio"}})
        with patch.object(cloud_bot, "is_telegram_user_allowed", return_value=True):
            result = await cloud_bot.build_step_guided_details(update, context)
        self.assertEqual(result, cloud_bot.STEP_ASSETS)
        self.assertEqual(context.user_data["build_data"]["about_text"], "We design thoughtful spaces.")
        details = context.user_data["build_data"]["contact_details"]
        self.assertEqual(details["email"], "hello@example.com")
        self.assertEqual(details["whatsapp"], "+234 801 234 5678")
        self.assertEqual(details["address"], "12 Example Road")
        self.assertEqual(details["social_links"], ["https://instagram.com/example"])


class GuidedWebsiteInlineFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_title_and_description_choices_advance_to_inline_item_picker(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(reply_text=AsyncMock(), text=None)
        title_query = SimpleNamespace(
            data="builder:title:0",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=title_query,
            effective_message=message,
            effective_user=SimpleNamespace(id=12345),
        )
        context = SimpleNamespace(user_data={
            "build_data": {"type": "store"},
            "title_option_values": ["Sample Store"],
        })
        self.assertEqual(await cloud_bot.build_step_title(update, context), cloud_bot.STEP_DESC)
        self.assertEqual(context.user_data["build_data"]["title"], "Sample Store")
        self.assertIsInstance(message.reply_text.await_args.kwargs["reply_markup"], cloud_bot.InlineKeyboardMarkup)

        message.reply_text.reset_mock()
        desc_query = SimpleNamespace(
            data="builder:desc:0",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update.callback_query = desc_query
        context.user_data["desc_option_values"] = ["A sample store description."]
        self.assertEqual(await cloud_bot.build_step_desc(update, context), cloud_bot.STEP_ITEMS)
        self.assertEqual(context.user_data["build_data"]["desc"], "A sample store description.")
        self.assertIsInstance(message.reply_text.await_args.kwargs["reply_markup"], cloud_bot.InlineKeyboardMarkup)

    async def test_custom_description_accepts_up_to_15000_characters(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        long_description = ("A detailed website design brief. " * 450).strip()
        message = SimpleNamespace(text=long_description, reply_text=AsyncMock())
        update = SimpleNamespace(callback_query=None, effective_message=message)
        context = SimpleNamespace(user_data={
            "build_data": {"type": "store"},
            "awaiting_custom_desc": True,
        })
        result = await cloud_bot.build_step_desc(update, context)
        self.assertEqual(result, cloud_bot.STEP_ITEMS)
        self.assertEqual(context.user_data["build_data"]["desc"], long_description)
        self.assertFalse(context.user_data["awaiting_custom_desc"])


class MiniAppSafetyTests(unittest.TestCase):
    def test_telegram_token_uses_canonical_environment_name(self):
        token = cloud_bot.resolve_telegram_bot_token({
            "TELEGRAM_BOT_TOKEN": " canonical-token ",
            "TELEGRAM_TOKEN": "legacy-token",
        })
        self.assertEqual(token, "canonical-token")

    def test_telegram_token_supports_legacy_environment_name(self):
        token = cloud_bot.resolve_telegram_bot_token({"TELEGRAM_TOKEN": " legacy-token "})
        self.assertEqual(token, "legacy-token")

    def test_telegram_token_is_empty_when_not_configured(self):
        self.assertEqual(cloud_bot.resolve_telegram_bot_token({}), "")

    def test_owner_check_rejects_unknown_user(self):
        self.assertFalse(cloud_bot.is_telegram_owner("unlisted-user"))

    def test_owner_check_accepts_configured_owner(self):
        cloud_bot.TELEGRAM_OWNER_IDS.add("test-owner")
        try:
            self.assertTrue(cloud_bot.is_telegram_owner("test-owner"))
        finally:
            cloud_bot.TELEGRAM_OWNER_IDS.discard("test-owner")

    def test_invalid_site_ids_are_rejected_before_storage_access(self):
        with patch.object(cloud_bot, "supabase_storage_request") as storage:
            for site_id in ("../escape", "bad/id", "", "a" * 101):
                with self.subTest(site_id=site_id):
                    with self.assertRaises(ValueError):
                        cloud_bot.download_site_from_supabase(site_id)
            storage.assert_not_called()

    def test_renderer_escapes_custom_content_and_preserves_controls(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "portfolio",
            "title": '<script>alert("x")</script>',
            "headline": '<img src=x onerror=alert(1)>',
            "primary_cta": '<b>Contact</b>',
            "items": ["Design", "Development"],
        })
        self.assertNotIn('<script>alert("x")</script>', html)
        self.assertNotIn('<img src=x onerror=alert(1)>', html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;img", html)
        self.assertIn("Design", html)
        self.assertIn("Development", html)

    def test_uploaded_brand_logo_and_background_apply_across_the_site(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "agency",
            "title": "Studio",
            "logo_image": "data:image/webp;base64,QUJD",
            "background_image": "data:image/jpeg;base64,REVG",
            "design_style": "luxury",
        })
        self.assertIn('class="brand-logo"', html)
        self.assertIn('src="data:image/webp;base64,QUJD"', html)
        self.assertIn("--site-background-image:url('data:image/jpeg;base64,REVG')", html)
        self.assertIn('body[data-design-style="luxury"] h1', html)
        self.assertIn('.about-inner,footer', html)

    def test_unsafe_logo_and_background_urls_are_rejected(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "agency",
            "logo_image": "javascript:alert(1)",
            "background_image": "https://attacker.example/image.jpg",
        })
        self.assertNotIn('src="javascript:alert(1)"', html)
        self.assertNotIn('url("https://attacker.example/image.jpg")', html)
        self.assertIn('<span class="brand-mark"', html)

    def test_legacy_renderer_never_falls_back_to_stock_or_decorative_hero_images(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "agency",
            "title": "SMM Connect",
            "desc": "Social media strategy and creative production.",
        })
        self.assertNotIn("images.unsplash.com", html)
        self.assertNotIn('class="hero-art"', html)
        self.assertIn('class="hero no-hero-image"', html)
        self.assertIn("art.hidden=true", html)

    def test_empty_store_does_not_show_invented_products(self):
        html = cloud_bot.render_interactive_webapp({"type": "store", "items": []})
        self.assertNotIn("Featured collection", html)
        self.assertNotIn("Everyday essentials", html)
        self.assertNotIn("New arrivals", html)

    def test_website_studio_type_menu_uses_inline_category_buttons(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=cloud_bot.TELEGRAM_OWNER_IDS.copy().pop() if cloud_bot.TELEGRAM_OWNER_IDS else 1),
            effective_message=message,
        )
        context = SimpleNamespace(user_data={})
        with patch.object(cloud_bot, "is_telegram_owner", return_value=True):
            result = asyncio.run(cloud_bot.build_start(update, context))
        self.assertEqual(result, cloud_bot.STEP_TYPE)
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertIn("🛍 Online Store", labels)
        self.assertIn("✨ Create something custom", labels)
        self.assertIn("📋 Paste a website prompt", labels)

    def test_invalid_custom_theme_colour_falls_back_safely(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "store",
            "theme_hex": "red; background:url(javascript:alert(1))",
        })
        self.assertIn("--accent:#10b981", html)

    def test_plain_language_colour_names_resolve_without_hex_input(self):
        self.assertEqual(cloud_bot.resolve_colour_name("Wine Red"), "#722F37")
        self.assertEqual(cloud_bot.resolve_colour_name("navy blue"), "#000080")
        self.assertEqual(cloud_bot.resolve_colour_name("rebeccapurple"), "#663399")
        self.assertIsNone(cloud_bot.resolve_colour_name("not a real colour"))

    async def test_custom_colour_step_accepts_a_typed_colour_name(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(text="Champagne Gold", reply_text=AsyncMock())
        update = SimpleNamespace(effective_message=message, callback_query=None)
        context = SimpleNamespace(user_data={
            "build_data": {},
            "awaiting_custom_colour_name": True,
        })
        result = await cloud_bot.build_step_theme(update, context)
        self.assertEqual(result, cloud_bot.STEP_STYLE)
        self.assertEqual(context.user_data["build_data"]["theme"], "custom")
        self.assertEqual(context.user_data["build_data"]["theme_hex"], "#F7E7CE")
        self.assertFalse(context.user_data["awaiting_custom_colour_name"])

    def test_mobile_navigation_has_accessible_toggle_and_menu(self):
        html = cloud_bot.render_interactive_webapp({"type": "agency", "title": "Demo"})
        self.assertIn('id="mobileMenuToggle"', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn('aria-controls="siteNavLinks"', html)
        self.assertIn('id="siteNavLinks"', html)
        self.assertIn("function closeMobileMenu()", html)
        self.assertIn("siteNav.querySelectorAll('a')", html)
        self.assertIn(".nav.menu-open .navlinks", html)

    def test_generated_site_response_sets_browser_security_headers(self):
        response = cloud_bot.generated_site_response("<html><body>Demo</body></html>")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertEqual(response.headers["Permissions-Policy"], "camera=(), microphone=(), geolocation=()")

    def test_generated_pages_include_accessible_breadcrumbs_and_schema(self):
        html = '<html><head><title>Demo</title><meta name="description" content="A demo site"></head><body><main id="home"><h1>Demo</h1></main></body></html>'
        rendered = cloud_bot.render_site_page(html, "demo_123", "services", "https://example.com/apps/demo_123/services")
        self.assertIn('aria-label="Breadcrumb"', rendered)
        self.assertIn('aria-current="page">Services</span>', rendered)
        self.assertIn('"@type": "BreadcrumbList"', rendered)
        self.assertIn('"position": 2, "name": "Services"', rendered)

    def test_blueprint_renderer_supports_dynamic_page_routes(self):
        source = cloud_bot.render_designed_website({
            "title": "SMM Connect",
            "desc": "Social media management and creative production.",
            "pages": [
                {"name": "Home", "purpose": "Introduce the studio."},
                {"name": "Services", "purpose": "Explore our services."},
                {"name": "Case Studies", "purpose": "Review selected work."},
            ],
        })
        self.assertEqual(
            cloud_bot.generated_site_page_slugs(source),
            {"home", "services", "case-studies", "contact"},
        )
        rendered = cloud_bot.render_site_page(
            source, "app_smm123", "case-studies",
            "https://example.com/apps/app_smm123/case-studies",
        )
        self.assertIn('data-current-page="case-studies"', rendered)
        self.assertIn('<title>Case Studies | SMM Connect</title>', rendered)
        self.assertIn('/apps/app_smm123/services', rendered)
        self.assertNotIn("__SITE_ID__", rendered)
        sitemap = cloud_bot.build_site_sitemap(
            "app_smm123", "https://example.com",
            cloud_bot.generated_site_page_slugs(source),
        )
        self.assertIn("/apps/app_smm123/case-studies", sitemap)

    def test_home_page_uses_one_canonical_url_and_breadcrumb_target(self):
        html = '<html><head><title>Demo</title><meta name="description" content="A demo site"></head><body><main id="home"></main></body></html>'
        root_url = "https://example.com/apps/demo_123"
        home = cloud_bot.render_site_page(html, "demo_123", "home", root_url)
        services = cloud_bot.render_site_page(html, "demo_123", "services", root_url + "/services")
        self.assertIn(f'<link rel="canonical" href="{root_url}">', home)
        self.assertIn(f'<a href="/apps/demo_123">{ "Home" }</a>', services)
        self.assertIn(f'"name": "Home", "item": "{root_url}"', services)
        self.assertNotIn(root_url + "/home", services)

    def test_generated_site_sitemap_lists_all_public_pages(self):
        sitemap = cloud_bot.build_site_sitemap("demo_123", "https://example.com/")
        self.assertIn("<urlset", sitemap)
        self.assertIn("https://example.com/apps/demo_123", sitemap)
        for page in ("services", "about", "contact"):
            self.assertIn(f"https://example.com/apps/demo_123/{page}", sitemap)

    def test_generated_site_robots_file_points_to_its_sitemap(self):
        robots = cloud_bot.build_site_robots("demo_123", "https://example.com/")
        self.assertIn("User-agent: *", robots)
        self.assertIn("Allow: /apps/demo_123", robots)
        self.assertIn("Sitemap: https://example.com/apps/demo_123/sitemap.xml", robots)

    def test_page_seo_includes_hero_image_in_social_sharing_metadata(self):
        html = '<html><head><title>Demo</title><meta name="description" content="A demo site"></head><body><img class="hero-photo" src="https://cdn.example.com/hero.jpg" alt="Demo"></body></html>'
        rendered = cloud_bot.render_site_page(html, "demo_123", "home", "https://example.com/apps/demo_123/home")
        self.assertIn('property="og:image" content="https://cdn.example.com/hero.jpg"', rendered)
        self.assertIn('name="twitter:card" content="summary_large_image"', rendered)
        self.assertIn('name="twitter:image" content="https://cdn.example.com/hero.jpg"', rendered)

    def test_generated_site_has_skip_link_focus_styles_and_named_navigation(self):
        html = cloud_bot.render_interactive_webapp({"type": "agency", "title": "Demo Studio"})
        self.assertIn('class="skip-link" href="#home">Skip to main content</a>', html)
        self.assertIn('aria-label="Main navigation"', html)
        self.assertIn('.skip-link:focus', html)
        self.assertIn(':focus-visible', html)
        self.assertNotIn('alt="Demo Studio featured image"', html)
        self.assertNotIn("images.unsplash.com", html)
        self.assertIn('class="hero no-hero-image"', html)

    def test_mobile_navigation_starts_hidden_until_menu_is_opened(self):
        html = cloud_bot.render_interactive_webapp({"type": "agency"})
        self.assertIn("@media(max-width:760px)", html)
        self.assertIn(".mobile-menu-toggle{display:inline-flex", html)
        self.assertIn(".navlinks{display:none;position:absolute", html)

    def test_enquiry_form_has_accessible_validation_feedback(self):
        html = cloud_bot.render_interactive_webapp({"type": "agency", "title": "Demo"})
        self.assertIn('id="requestFeedback"', html)
        self.assertIn('aria-live="polite"', html)
        self.assertIn("Please enter your name (at least 2 characters).", html)
        self.assertIn("Please enter a valid phone number or email address.", html)
        self.assertIn("Your request was sent successfully.", html)
        self.assertIn("We could not send your request.", html)

    def test_enquiry_form_uses_name_and_contact_autocomplete(self):
        html = cloud_bot.render_interactive_webapp({"type": "agency"})
        self.assertIn('autocomplete="name"', html)
        self.assertIn('autocomplete="email"', html)
        self.assertIn('minlength="2"', html)
        self.assertIn('minlength="5"', html)

    def test_store_cart_persists_per_site_and_validates_saved_items(self):
        html = cloud_bot.render_interactive_webapp({"type": "store", "title": "Demo Store"})
        self.assertIn("website-cart:", html)
        self.assertIn("localStorage.getItem(cartStorageKey)", html)
        self.assertIn("localStorage.setItem(cartStorageKey", html)
        self.assertIn("Number.isInteger(item.quantity)", html)
        self.assertIn("data-site-id=", cloud_bot.render_site_page(html, "app_demo123", "home"))

    def test_cart_is_persisted_after_quantity_and_remove_updates(self):
        html = cloud_bot.render_interactive_webapp({"type": "store"})
        self.assertIn("persistCart();", html)
        self.assertIn("cart.splice(i,1);renderCart();", html)
        self.assertIn("item.quantity=Math.min(99", html)


class MiniAppDesignUpgradeTests(unittest.TestCase):
    def test_website_categories_receive_distinct_experience_sections(self):
        expected = {
            "store": "THE COLLECTION",
            "booking": "THE BOOKING EXPERIENCE",
            "crypto": "DIGITAL ASSET OVERVIEW",
            "portfolio": "SELECTED WORK",
            "agency": "HOW THE WORK COMES TOGETHER",
            "restaurant": "MENU &amp; EXPERIENCE",
            "real_estate": "PROPERTY DISCOVERY",
            "education": "LEARNING PATHWAYS",
            "events": "EVENT GUIDE",
            "saas": "PLATFORM OVERVIEW",
            "fitness": "PROGRAMMES &amp; SERVICES",
            "blog": "THE EDITORIAL",
            "custom": "SITE OVERVIEW",
        }
        for site_type, heading in expected.items():
            with self.subTest(site_type=site_type):
                html = cloud_bot.render_interactive_webapp({"type": site_type})
                self.assertIn('class="experience experience-' + site_type + '"', html)
                self.assertIn(heading, html)
                self.assertIn('id="experience"', html)

    def test_experience_section_uses_blueprint_features_and_escapes_content(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "saas",
            "features": [
                {"name": "<script>Injected</script>", "details": "Owner-requested feature", "kind": "feature"}
            ],
        })
        self.assertIn("&lt;script&gt;Injected&lt;/script&gt;", html)
        self.assertNotIn("<script>Injected</script>", html)
        self.assertIn("Owner-requested feature", html)
        self.assertIn("PLATFORM OVERVIEW", html)


    def test_supported_design_styles_are_applied(self):
        for style in ("minimalist", "luxury", "modern", "corporate", "creative", "futuristic", "elegant"):
            with self.subTest(style=style):
                html = cloud_bot.render_interactive_webapp({"type": "agency", "design_style": style})
                self.assertIn(f'data-design-style="{style}"', html)

    def test_unknown_design_style_falls_back_to_modern(self):
        html = cloud_bot.render_interactive_webapp({"design_style": 'modern" onload="alert(1)'})
        self.assertIn('data-design-style="modern"', html)
        self.assertNotIn('onload="alert(1)', html)

    def test_visitor_theme_toggle_and_reduced_motion_support_exist(self):
        html = cloud_bot.render_interactive_webapp({"animations": True})
        self.assertIn('id="themeToggle"', html)
        self.assertIn('Switch to dark theme', html)
        self.assertIn('prefers-reduced-motion:reduce', html)
        self.assertIn('data-animations="on"', html)

    def test_animation_can_be_disabled(self):
        html = cloud_bot.render_interactive_webapp({"animations": False})
        self.assertIn('data-animations="off"', html)

    def test_seo_and_social_preview_metadata_are_escaped(self):
        html = cloud_bot.render_interactive_webapp({
            "title": 'A Brand "Online"',
            "desc": '<script>alert("x")</script> Useful description',
        })
        self.assertIn('<meta name="description"', html)
        self.assertIn('property="og:title"', html)
        self.assertIn('name="twitter:card"', html)
        self.assertIn('application/ld+json', html)
        self.assertNotIn('<script>alert("x")</script>', html)


    def test_listing_controls_include_category_filter_and_price_sort(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "store",
            "items": [
                {"name": "T-shirt", "price": "₦12,000", "category": "Clothing"},
                {"name": "Sneakers", "price": "₦35,000", "category": "Footwear"},
            ],
        })
        self.assertIn('id="itemCategory"', html)
        self.assertIn('value="price_low"', html)
        self.assertIn('value="price_high"', html)
        self.assertIn('id="clearListingFilters"', html)
        self.assertIn('"category": "Clothing"', html)
        self.assertIn("numericPrice", html)
        self.assertIn("matchesCategory", html)

    def test_each_generated_page_has_unique_seo_metadata_and_canonical_url(self):
        source = (
            '<!doctype html><html><head><title>Sample Brand</title>'
            '<meta name="description" content="A sample brand description.">'
            '<meta property="og:title" content="Sample Brand">'
            '<meta property="og:description" content="A sample brand description.">'
            '<meta name="twitter:title" content="Sample Brand">'
            '<meta name="twitter:description" content="A sample brand description.">'
            '</head><body><div class="navlinks"></div></body></html>'
        )
        page = cloud_bot.render_site_page(
            source, "sample_123", "services",
            "https://example.com/apps/sample_123/services",
        )
        self.assertIn("<title>Services | Sample Brand</title>", page)
        self.assertIn('rel="canonical" href="https://example.com/apps/sample_123/services"', page)
        self.assertIn('property="og:url" content="https://example.com/apps/sample_123/services"', page)
        self.assertIn('name="twitter:description"', page)
        self.assertIn('"@type": "WebPage"', page)
        self.assertIn('"url": "https://example.com/apps/sample_123/services"', page)

    def test_home_page_seo_title_stays_brand_name(self):
        source = '<html><head><title>Sample Brand</title><meta name="description" content="Brand description"></head><body><div class="navlinks"></div></body></html>'
        page = cloud_bot.render_site_page(source, "sample_123", "home", "https://example.com/apps/sample_123")
        self.assertIn("<title>Sample Brand</title>", page)
        self.assertIn('rel="canonical" href="https://example.com/apps/sample_123"', page)


class MiniAppInputHardeningTests(unittest.TestCase):
    def test_renderer_restricts_untrusted_site_type_before_html_interpolation(self):
        html = cloud_bot.render_interactive_webapp({
            "type": 'store" onmouseover="alert(1)',
            "title": "Safe\x00Title",
            "desc": "Description\x00text",
        })
        self.assertIn('data-site-type="custom"', html)
        self.assertNotIn('onmouseover="alert(1)', html)

    def test_renderer_removes_null_bytes_from_user_controlled_text(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "store",
            "title": "Safe\x00Title",
            "desc": "Description\x00text",
        })
        self.assertNotIn("\x00", html)
        self.assertIn("SafeTitle", html)

    def test_renderer_handles_malformed_types_and_theme_without_crashing(self):
        html = cloud_bot.render_interactive_webapp({
            "type": ["not", "a", "type"],
            "theme": ["not", "hashable"],
            "items": {"unexpected": "object"},
            "images": ["javascript:alert(1)", "https://user:pass@example.com/image.png"],
        })
        self.assertIn('data-site-type="custom"', html)
        self.assertIn("--accent:#10b981", html)
        self.assertNotIn("javascript:alert(1)", html)
        self.assertNotIn("user:pass@example.com", html)

    def test_renderer_limits_and_escapes_custom_listing_content(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "store",
            "items": [{"name": '<svg onload="alert(1)">', "price": "<b>free</b>"}],
        })
        self.assertIn('\\u003csvg', html)
        self.assertNotIn('<svg onload="alert(1)">', html)

    def test_atomic_site_writer_rejects_invalid_id_before_writing(self):
        with patch.object(cloud_bot, "GENERATED_SITES_DIR", "/tmp/unused-miniapp-tests"):
            with self.assertRaises(ValueError):
                cloud_bot.write_site_file_atomic("../escape", "<html></html>")

    def test_atomic_site_writer_replaces_file_and_leaves_no_temp_file(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as folder, patch.object(cloud_bot, "GENERATED_SITES_DIR", folder):
            path = cloud_bot.write_site_file_atomic("app_atomic", "<html>new</html>")
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "<html>new</html>")
            self.assertEqual(os.listdir(folder), ["app_atomic.html"])


class PreviewSaveConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_rapid_duplicate_save_callbacks_only_start_one_write(self):
        import asyncio
        from unittest.mock import AsyncMock

        entered_answer = asyncio.Event()
        release_answer = asyncio.Event()
        project = {
            "site_id": "app_race123", "user_id": 12345, "title": "Before",
            "type": "store", "updated_at": 10,
        }
        draft = {
            "html": "<html>new</html>",
            "data": {"title": "After", "type": "store"},
            "site_id": "app_race123", "user_id": 12345,
            "base_updated_at": 10, "saving": False,
            "expires_at": 9999999999,
        }
        cloud_bot.EDIT_PREVIEW_DRAFTS["race-token"] = draft

        class FakeQuery:
            data = "editpreview:save:race-token"
            from_user = type("User", (), {"id": 12345})()
            def __init__(self, block=False):
                self.block = block
                self.answer = AsyncMock(side_effect=self._answer)
                self.edit_message_text = AsyncMock()
            async def _answer(self, *args, **kwargs):
                if self.block:
                    entered_answer.set()
                    await release_answer.wait()

        first_query = FakeQuery(block=True)
        second_query = FakeQuery()
        first_update = type("Update", (), {"callback_query": first_query})()
        second_update = type("Update", (), {"callback_query": second_query})()
        with patch.object(cloud_bot, "is_telegram_owner", return_value=True), \
             patch.object(cloud_bot, "load_saved_projects", return_value=[project]), \
             patch.object(cloud_bot, "download_site_from_supabase", return_value="<html>old</html>"), \
             patch.object(cloud_bot, "upload_site_to_supabase") as upload, \
             patch.object(cloud_bot, "write_site_file_atomic"), \
             patch.object(cloud_bot, "save_saved_projects"):
            first_task = asyncio.create_task(cloud_bot.tg_edit_preview_callback(first_update, None))
            await entered_answer.wait()
            self.assertTrue(draft["saving"])
            await cloud_bot.tg_edit_preview_callback(second_update, None)
            self.assertIn("already being saved", second_query.answer.call_args.args[0])
            release_answer.set()
            await first_task
        upload.assert_called_once_with("app_race123", "<html>new</html>")
        self.assertNotIn("race-token", cloud_bot.EDIT_PREVIEW_DRAFTS)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class _FakeTelegramBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)


class _FakeTelegramApp:
    def __init__(self):
        self.bot = _FakeTelegramBot()


def _request_from_ip(ip="203.0.113.10"):
    from starlette.requests import Request

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/site-request",
        "raw_path": b"/api/site-request",
        "query_string": b"",
        "headers": [],
        "client": (ip, 12345),
        "server": ("testserver", 80),
    }
    return Request(scope)


class WebsiteRequestEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_owners = cloud_bot.TELEGRAM_OWNER_IDS
        self.old_app = cloud_bot.tg_app_global
        self.old_limits = cloud_bot.SITE_REQUEST_RATE_LIMIT
        self.old_idempotency = cloud_bot.SITE_REQUEST_IDEMPOTENCY
        cloud_bot.TELEGRAM_OWNER_IDS = {"12345"}
        cloud_bot.tg_app_global = _FakeTelegramApp()
        cloud_bot.SITE_REQUEST_RATE_LIMIT = {}
        cloud_bot.SITE_REQUEST_IDEMPOTENCY = {}

    def tearDown(self):
        cloud_bot.TELEGRAM_OWNER_IDS = self.old_owners
        cloud_bot.tg_app_global = self.old_app
        cloud_bot.SITE_REQUEST_RATE_LIMIT = self.old_limits
        cloud_bot.SITE_REQUEST_IDEMPOTENCY = self.old_idempotency

    async def test_external_request_is_forwarded_to_configured_owner(self):
        result = await cloud_bot.submit_site_request(
            {
                "title": "Demo Store",
                "type": "store_checkout",
                "customer": {"name": "Ada", "contact": "ada@example.com"},
                "items": [{"name": "T-shirt", "quantity": 2, "price": "₦5,000"}],
            },
            _request_from_ip(),
        )
        self.assertEqual(result, {"ok": True})
        messages = cloud_bot.tg_app_global.bot.messages
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["chat_id"], 12345)
        self.assertIn("Demo Store", messages[0]["text"])
        self.assertIn("2 × T-shirt", messages[0]["text"])

    async def test_idempotency_key_prevents_duplicate_owner_notifications(self):
        request = _request_from_ip()
        request.scope["headers"] = [(b"idempotency-key", b"request-reference-123456")]
        payload = {"customer": {"name": "Ada", "contact": "ada@example.com"}}
        first = await cloud_bot.submit_site_request(payload, request)
        second = await cloud_bot.submit_site_request(payload, request)
        self.assertEqual(first, {"ok": True})
        self.assertEqual(second, {"ok": True, "duplicate": True})
        self.assertEqual(len(cloud_bot.tg_app_global.bot.messages), 1)

    async def test_idempotency_rejects_invalid_reference(self):
        request = _request_from_ip()
        request.scope["headers"] = [(b"idempotency-key", b"bad")]
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request({"customer": {"name": "Ada"}}, request)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_external_request_requires_customer_details_or_items(self):
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request(
                {"title": "Demo Store", "customer": {}, "items": []},
                _request_from_ip(),
            )
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_external_request_is_rate_limited_after_five_requests(self):
        payload = {"customer": {"name": "Customer"}}
        for _ in range(5):
            await cloud_bot.submit_site_request(payload, _request_from_ip())
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request(payload, _request_from_ip())
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(len(cloud_bot.tg_app_global.bot.messages), 5)

    async def test_external_request_returns_service_unavailable_without_delivery_setup(self):
        cloud_bot.tg_app_global = None
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request(
                {"customer": {"name": "Customer"}},
                _request_from_ip(),
            )
        self.assertEqual(raised.exception.status_code, 503)

    async def test_expired_edit_preview_is_removed_and_rejected(self):
        cloud_bot.EDIT_PREVIEW_DRAFTS["expired-test"] = {
            "html": "<p>preview</p>",
            "expires_at": 0,
        }
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            cloud_bot.get_active_edit_preview("expired-test")
        self.assertEqual(raised.exception.status_code, 404)
        self.assertNotIn("expired-test", cloud_bot.EDIT_PREVIEW_DRAFTS)

    async def test_external_request_rejects_non_object_customer(self):
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request({"customer": "not-an-object"}, _request_from_ip())
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_external_request_rejects_invalid_item_quantity(self):
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request({"items": [{"name": "Item", "quantity": 100}]}, _request_from_ip())
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_external_request_rejects_oversized_fields(self):
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request({"customer": {"name": "x" * 101}}, _request_from_ip())
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_external_request_rejects_too_many_items(self):
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request({"items": [{"name": "Item", "quantity": 1}] * 31}, _request_from_ip())
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_external_request_rejects_oversized_body(self):
        request = _request_from_ip()
        request.scope["headers"] = [(b"content-length", b"20000")]
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.submit_site_request({"customer": {"name": "Customer"}}, request)
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(cloud_bot.tg_app_global.bot.messages, [])

    async def test_generated_app_route_rejects_malformed_site_id(self):
        for site_id in ("../escape", "bad/id", "", "x" * 101):
            with self.subTest(site_id=site_id):
                with self.assertRaises(cloud_bot.HTTPException) as raised:
                    await cloud_bot.serve_generated_app(site_id)
                self.assertEqual(raised.exception.status_code, 404)

    async def test_multi_page_renderer_adds_distinct_page_routes(self):
        source = '<html><head><style>body{margin:0}</style></head><body><header><nav><a class="brand" href="#home">Demo</a><div class="navlinks"><a href="#home">Home</a></div></nav></header><main id="home"><section id="offerings">Services</section><section id="about">About</section></main><footer id="contact">Contact</footer></body></html>'
        rendered = cloud_bot.render_site_page(source, "app_demo123", "services")
        self.assertIn('data-current-page="services"', rendered)
        self.assertIn('href="/apps/app_demo123">Home</a>', rendered)
        self.assertIn('href="/apps/app_demo123/services">Services</a>', rendered)
        self.assertIn('href="/apps/app_demo123/about">About</a>', rendered)
        self.assertIn('href="/apps/app_demo123/contact">Contact</a>', rendered)
        self.assertIn('body[data-current-page="services"] #home>.hero', rendered)

    async def test_multi_page_route_returns_requested_page(self):
        html = '<html><head><style></style></head><body><div class="navlinks"></div><main id="home"><section id="offerings">Services</section><section id="about">About</section></main><footer id="contact">Contact</footer></body></html>'
        with patch.object(cloud_bot, "get_generated_site_html", return_value=html):
            response = await cloud_bot.serve_generated_app_page("app_demo123", "about")
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-current-page="about"', response.body.decode("utf-8"))

    async def test_multi_page_route_rejects_unknown_page(self):
        with self.assertRaises(cloud_bot.HTTPException) as raised:
            await cloud_bot.serve_generated_app_page("app_demo123", "admin")
        self.assertEqual(raised.exception.status_code, 404)



class FailedBuildCleanupTests(unittest.TestCase):
    def test_optional_image_cleanup_removes_partially_uploaded_image(self):
        with patch.object(cloud_bot, "supabase_storage_request") as storage:
            cloud_bot.cleanup_site_image("app_image01")
        storage.assert_called_once_with("DELETE", "sites/app_image01.jpg")

    def test_optional_image_cleanup_rejects_invalid_site_id(self):
        with patch.object(cloud_bot, "supabase_storage_request") as storage:
            with self.assertRaises(ValueError):
                cloud_bot.cleanup_site_image("../invalid")
            storage.assert_not_called()

    def test_cleanup_removes_cloud_html_and_image_and_local_file(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp_dir:
            site_id = "app_cleanup01"
            local_file = Path(temp_dir) / f"{site_id}.html"
            local_file.write_text("<html>partial</html>", encoding="utf-8")
            with (
                patch.object(cloud_bot, "GENERATED_SITES_DIR", temp_dir),
                patch.object(cloud_bot, "supabase_storage_request") as storage,
            ):
                cloud_bot.cleanup_failed_site_build(site_id)
            self.assertFalse(local_file.exists())
            self.assertEqual(
                [call.args[:2] for call in storage.call_args_list],
                [("DELETE", f"sites/{site_id}.html"), ("DELETE", f"sites/{site_id}.jpg")],
            )

    def test_cleanup_rejects_invalid_site_id_before_storage_access(self):
        with patch.object(cloud_bot, "supabase_storage_request") as storage:
            with self.assertRaises(ValueError):
                cloud_bot.cleanup_failed_site_build("../invalid")
            storage.assert_not_called()


class StorageReliabilityTests(unittest.TestCase):
    def test_site_upload_verifies_the_saved_html(self):
        with patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
             patch.object(cloud_bot, "supabase_storage_request") as storage, \
             patch.object(cloud_bot, "download_site_from_supabase", return_value="<html>ok</html>"):
            cloud_bot.upload_site_to_supabase("app_test123", "<html>ok</html>")
        storage.assert_called_once()
        self.assertEqual(storage.call_args.args[:2], ("POST", "sites/app_test123.html"))

    def test_site_upload_fails_if_read_after_write_does_not_match(self):
        with patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
             patch.object(cloud_bot, "supabase_storage_request"), \
             patch.object(cloud_bot, "download_site_from_supabase", return_value="<html>old</html>"):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                cloud_bot.upload_site_to_supabase("app_test123", "<html>new</html>")

    def test_missing_local_site_is_restored_atomically_from_storage(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            old_dir = cloud_bot.GENERATED_SITES_DIR
            cloud_bot.GENERATED_SITES_DIR = folder
            try:
                with patch.object(cloud_bot, "download_site_from_supabase", return_value="<html>restored</html>"):
                    restored = cloud_bot.ensure_site_file_available("app_restore")
                with open(restored, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), "<html>restored</html>")
                self.assertFalse(os.path.exists(restored + ".restore.tmp"))
            finally:
                cloud_bot.GENERATED_SITES_DIR = old_dir

    def test_transient_storage_error_is_retried_and_then_succeeds(self):
        import requests

        response = unittest.mock.Mock()
        response.status_code = 200
        response.content = b"ok"
        response.raise_for_status.return_value = None
        with patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
             patch.object(cloud_bot, "SUPABASE_URL", "https://storage.example"), \
             patch.object(cloud_bot, "SUPABASE_SERVICE_ROLE_KEY", "test-key"), \
             patch.object(cloud_bot.requests, "request") as request_mock, \
             patch.object(cloud_bot.time, "sleep"):
            request_mock.side_effect = [requests.ConnectionError("temporary"), response]
            result = cloud_bot.supabase_storage_request("GET", "sites/app_test.html")
        self.assertIs(result, response)
        self.assertEqual(request_mock.call_count, 2)

    def test_client_storage_error_is_not_retried(self):
        import requests

        response = unittest.mock.Mock()
        response.status_code = 400
        error = requests.HTTPError("bad request", response=response)
        response.raise_for_status.side_effect = error
        with patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
             patch.object(cloud_bot, "SUPABASE_URL", "https://storage.example"), \
             patch.object(cloud_bot, "SUPABASE_SERVICE_ROLE_KEY", "test-key"), \
             patch.object(cloud_bot.requests, "request") as request_mock, \
             patch.object(cloud_bot.time, "sleep"):
            request_mock.return_value = response
            with self.assertRaises(requests.HTTPError):
                cloud_bot.supabase_storage_request("GET", "sites/app_test.html")
        self.assertEqual(request_mock.call_count, 1)


class StorageFallbackTests(unittest.TestCase):
    def test_project_index_fails_closed_when_supabase_is_temporarily_unavailable(self):
        import json
        import os
        import tempfile
        import requests

        cached_projects = [{"site_id": "app_cached", "title": "Cached site"}]
        with tempfile.TemporaryDirectory() as folder:
            cache_path = os.path.join(folder, "projects.json")
            with open(cache_path, "w", encoding="utf-8") as handle:
                json.dump(cached_projects, handle)
            with patch.object(cloud_bot, "PROJECTS_INDEX_PATH", cache_path), \
                 patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
                 patch.object(cloud_bot, "download_projects_index", side_effect=requests.ConnectionError("offline")):
                with self.assertRaisesRegex(RuntimeError, "no cached data was used"):
                    cloud_bot.load_saved_projects()

    def test_missing_cloud_index_can_initialize_from_local_cache(self):
        import json
        import os
        import tempfile
        import requests

        cached_projects = [{"site_id": "app_cached", "title": "Cached site"}]
        response = unittest.mock.Mock()
        response.status_code = 404
        missing = requests.HTTPError("missing", response=response)
        with tempfile.TemporaryDirectory() as folder:
            cache_path = os.path.join(folder, "projects.json")
            with open(cache_path, "w", encoding="utf-8") as handle:
                json.dump(cached_projects, handle)
            with patch.object(cloud_bot, "PROJECTS_INDEX_PATH", cache_path), \
                 patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
                 patch.object(cloud_bot, "download_projects_index", side_effect=missing):
                self.assertEqual(cloud_bot.load_saved_projects(), cached_projects)

    def test_project_index_is_not_reported_saved_when_supabase_write_fails(self):
        import os
        import tempfile

        projects = [{"site_id": "app_new", "title": "New site"}]
        with tempfile.TemporaryDirectory() as folder:
            cache_path = os.path.join(folder, "projects.json")
            with patch.object(cloud_bot, "PROJECTS_INDEX_PATH", cache_path), \
                 patch.object(cloud_bot, "supabase_storage_configured", return_value=True), \
                 patch.object(cloud_bot, "upload_projects_index", side_effect=RuntimeError("storage unavailable")):
                with self.assertRaisesRegex(RuntimeError, "storage unavailable"):
                    cloud_bot.save_saved_projects(projects)
            self.assertFalse(os.path.exists(cache_path))


class DashboardAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_callback_rejects_non_owner_before_loading_projects(self):
        class FakeQuery:
            data = "appdash:delete:app_private"
            from_user = type("User", (), {"id": 999999})()
            async def answer(self, *args, **kwargs):
                self.answered = True

        query = FakeQuery()
        update = type("Update", (), {"callback_query": query, "effective_user": query.from_user})()
        context = type("Context", (), {"user_data": {}})()
        with patch.object(cloud_bot, "is_telegram_owner", return_value=False), \
             patch.object(cloud_bot, "load_saved_projects") as load_projects:
            await cloud_bot.tg_app_dashboard_callback(update, context)
        load_projects.assert_not_called()
        self.assertTrue(query.answered)



class DirectEditPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_edit_persists_the_mutated_project_list_without_reloading_stale_data(self):
        project = {
            "site_id": "app_test123",
            "user_id": 12345,
            "title": "Before",
            "type": "store",
            "build_data": {"type": "store", "title": "Before", "items": ["Item"]},
        }
        projects = [project]
        message = type("Message", (), {})()
        async def reply_text(*args, **kwargs):
            return type("Status", (), {"edit_text": self._edit_text})()
        message.reply_text = reply_text
        async def edit_text(*args, **kwargs):
            return None
        self._edit_text = edit_text
        update = type("Update", (), {
            "effective_user": type("User", (), {"id": 12345})(),
            "message": message,
        })()
        context = type("Context", (), {"args": ["app_test123", "title", "After"]})()
        with patch.object(cloud_bot, "is_telegram_owner", return_value=True), \
             patch.object(cloud_bot, "load_saved_projects", return_value=projects), \
             patch.object(cloud_bot, "render_interactive_webapp", return_value="<html>updated</html>"), \
             patch.object(cloud_bot, "upload_site_to_supabase"), \
             patch.object(cloud_bot, "save_saved_projects") as save_projects, \
             patch.object(cloud_bot, "write_site_file_atomic"):
            await cloud_bot.tg_edit(update, context)
        self.assertEqual(project["title"], "After")
        save_projects.assert_called_once_with(projects)



class PublicEndpointExposureTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_mining_status_does_not_return_private_account_responses(self):
        original = cloud_bot.MINING_STATUS_STORE
        cloud_bot.MINING_STATUS_STORE = {
            "Account-1": {
                "@private_bot": {
                    "status": "READY TO CLAIM",
                    "last_response": "private account message",
                    "timestamp": 123,
                }
            }
        }
        try:
            result = await cloud_bot.get_mining_status()
        finally:
            cloud_bot.MINING_STATUS_STORE = original
        self.assertEqual(result, {"status": "online"})
        self.assertNotIn("accounts", result)
        self.assertNotIn("private account message", str(result))

    def test_telegram_api_credentials_are_not_filled_with_embedded_defaults(self):
        with patch.object(cloud_bot, "TELEGRAM_API_ID", 0), \
             patch.object(cloud_bot, "TELEGRAM_API_HASH", ""):
            self.assertFalse(cloud_bot.telegram_session_credentials_configured())

    def test_telegram_session_requires_both_real_api_credentials(self):
        with patch.object(cloud_bot, "TELEGRAM_API_ID", 123456), \
             patch.object(cloud_bot, "TELEGRAM_API_HASH", "configured-test-hash"):
            self.assertTrue(cloud_bot.telegram_session_credentials_configured())

class BuildErrorPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_image_configuration_is_reported_without_exposing_secrets(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        message = SimpleNamespace(reply_text=AsyncMock(), text="emerald")
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=12345),
        )
        context = SimpleNamespace(user_data={"build_data": {"type": "store", "title": "Test Store"}})

        with patch.object(
            cloud_bot,
            "generate_hero_image_data_uri",
            side_effect=RuntimeError("Hero image generation is not configured. Add GEMINI_API_KEY to Render."),
        ):
            await cloud_bot.publish_built_site(update, context)

        replies = [call.args[0] for call in message.reply_text.await_args_list]
        self.assertEqual(len(replies), 2)
        self.assertIn("AI image generation is not configured", replies[-1])
        self.assertNotIn("test-secret", replies[-1])
        self.assertNotIn("private storage endpoint details", replies[-1])



class CommandRateLimitTests(unittest.TestCase):
    def setUp(self):
        cloud_bot.COMMAND_RATE_LIMITS.clear()

    def test_allows_five_requests_then_limits_sixth(self):
        with patch.object(cloud_bot.time, "monotonic", return_value=100.0):
            for _ in range(5):
                self.assertTrue(cloud_bot.allow_command_request("telegram", 77, "crypto"))
            self.assertFalse(cloud_bot.allow_command_request("telegram", 77, "crypto"))

    def test_rate_limits_are_isolated_by_user_platform_and_command(self):
        with patch.object(cloud_bot.time, "monotonic", return_value=100.0):
            for _ in range(5):
                cloud_bot.allow_command_request("telegram", 77, "crypto")
            self.assertTrue(cloud_bot.allow_command_request("telegram", 88, "crypto"))
            self.assertTrue(cloud_bot.allow_command_request("discord", 77, "crypto"))
            self.assertTrue(cloud_bot.allow_command_request("telegram", 77, "ai"))

    def test_rate_limit_expires_after_window(self):
        with patch.object(cloud_bot.time, "monotonic", return_value=100.0):
            for _ in range(5):
                cloud_bot.allow_command_request("telegram", 77, "crypto")
        with patch.object(cloud_bot.time, "monotonic", return_value=161.0):
            self.assertTrue(cloud_bot.allow_command_request("telegram", 77, "crypto"))

    def test_missing_user_is_rejected(self):
        self.assertFalse(cloud_bot.allow_command_request("telegram", None, "crypto"))

class GeneratedSiteRobotsTests(unittest.TestCase):
    def test_robots_txt_uses_real_newlines_and_points_to_sitemap(self):
        robots = cloud_bot.build_site_robots("app_demo123", "https://example.com/")
        self.assertEqual(robots.splitlines(), [
            "User-agent: *",
            "Allow: /apps/app_demo123",
            "Sitemap: https://example.com/apps/app_demo123/sitemap.xml",
        ])


class ContactValidationTests(unittest.IsolatedAsyncioTestCase):
    def test_contact_validator_accepts_email_and_international_phone(self):
        self.assertTrue(cloud_bot.is_valid_contact("customer@example.com"))
        self.assertTrue(cloud_bot.is_valid_contact("+234 801 234 5678"))
        self.assertTrue(cloud_bot.is_valid_contact("(212) 555-0123"))

    def test_contact_validator_rejects_malformed_values(self):
        for value in ("abcde", "customer@", "name@localhost", "12345", "+123456"):
            with self.subTest(value=value):
                self.assertFalse(cloud_bot.is_valid_contact(value))

    def test_generated_request_form_uses_real_contact_validation(self):
        html = cloud_bot.render_interactive_webapp({"type": "agency"})
        self.assertIn("function isValidContact(value)", html)
        self.assertIn("if(!isValidContact(contact))", html)

    async def test_external_request_rejects_malformed_contact(self):
        with patch.object(cloud_bot, "tg_app_global", _FakeTelegramApp()), \
             patch.object(cloud_bot, "TELEGRAM_OWNER_IDS", {"12345"}):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.submit_site_request(
                    {"customer": {"name": "Ada", "contact": "not-a-contact"}},
                    _request_from_ip("203.0.113.88"),
                )
        self.assertEqual(raised.exception.status_code, 400)


class PublicWebsiteOriginTests(unittest.IsolatedAsyncioTestCase):
    def test_public_origin_requires_configured_https_url(self):
        with patch.dict(cloud_bot.os.environ, {"RENDER_EXTERNAL_URL": "https://sites.example.com/"}, clear=False):
            self.assertEqual(cloud_bot.get_public_site_base_url(), "https://sites.example.com")
        with patch.dict(cloud_bot.os.environ, {"RENDER_EXTERNAL_URL": "http://attacker.example"}, clear=False):
            self.assertEqual(cloud_bot.get_public_site_base_url(), "")
        with patch.dict(cloud_bot.os.environ, {"RENDER_EXTERNAL_URL": "https://user:pass@example.com"}, clear=False):
            self.assertEqual(cloud_bot.get_public_site_base_url(), "")

    async def test_sitemap_uses_configured_origin_not_request_host(self):
        from unittest.mock import AsyncMock
        request = _request_from_ip()
        request.scope["server"] = ("attacker.example", 80)
        with (
            patch.dict(cloud_bot.os.environ, {"RENDER_EXTERNAL_URL": "https://trusted.example"}, clear=False),
            patch.object(cloud_bot, "get_generated_site_html", new=AsyncMock(return_value="<html></html>")),
        ):
            response = await cloud_bot.serve_generated_site_sitemap("app_safe123", request)
        self.assertIn("https://trusted.example/apps/app_safe123", response.body.decode())
        self.assertNotIn("attacker.example", response.body.decode())

    async def test_page_canonical_url_uses_configured_origin_not_request_host(self):
        from unittest.mock import AsyncMock
        request = _request_from_ip()
        request.scope["server"] = ("attacker.example", 80)
        html = '<html><head><title>Demo</title></head><body><main id="home"></main></body></html>'
        with (
            patch.dict(cloud_bot.os.environ, {"RENDER_EXTERNAL_URL": "https://trusted.example"}, clear=False),
            patch.object(cloud_bot, "get_generated_site_html", new=AsyncMock(return_value=html)),
        ):
            response = await cloud_bot.serve_generated_app_page("app_safe123", "services", request)
        body = response.body.decode()
        self.assertIn('rel="canonical" href="https://trusted.example/apps/app_safe123/services"', body)
        self.assertNotIn("attacker.example", body)

    async def test_sitemap_fails_closed_when_public_origin_is_missing(self):
        from unittest.mock import AsyncMock
        request = _request_from_ip()
        with (
            patch.dict(cloud_bot.os.environ, {"RENDER_EXTERNAL_URL": ""}, clear=False),
            patch.object(cloud_bot, "get_generated_site_html", new=AsyncMock(return_value="<html></html>")),
        ):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.serve_generated_site_sitemap("app_safe123", request)
        self.assertEqual(raised.exception.status_code, 503)


class PreviewIframeIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_iframe_is_sandboxed_and_sends_no_referrer(self):
        token = "preview-isolation-test"
        original = cloud_bot.EDIT_PREVIEW_DRAFTS.get(token)
        cloud_bot.EDIT_PREVIEW_DRAFTS[token] = {"html": "<html><body>preview</body></html>", "expires_at": cloud_bot.time.time() + 60}
        try:
            response = await cloud_bot.serve_edit_preview(token)
        finally:
            if original is None:
                cloud_bot.EDIT_PREVIEW_DRAFTS.pop(token, None)
            else:
                cloud_bot.EDIT_PREVIEW_DRAFTS[token] = original
        body = response.body.decode()
        self.assertIn('sandbox="allow-scripts allow-forms"', body)
        self.assertIn('referrerpolicy="no-referrer"', body)
        self.assertIn('src="/preview-content/preview-isolation-test"', body)


class PreviewSaveRollbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_failure_restores_previous_published_html(self):
        from unittest.mock import AsyncMock, call
        project = {
            "site_id": "app_rollback1", "user_id": 12345, "title": "Before",
            "type": "store", "updated_at": 10,
        }
        draft = {
            "html": "<html>new</html>",
            "data": {"title": "After", "type": "store"},
            "site_id": "app_rollback1", "user_id": 12345,
            "base_updated_at": 10, "saving": False,
            "expires_at": 9999999999,
        }
        cloud_bot.EDIT_PREVIEW_DRAFTS["rollback-token"] = draft

        class FakeQuery:
            data = "editpreview:save:rollback-token"
            from_user = type("User", (), {"id": 12345})()
            answer = AsyncMock()
            edit_message_text = AsyncMock()

        update = type("Update", (), {"callback_query": FakeQuery()})()
        try:
            with (
                patch.object(cloud_bot, "is_telegram_owner", return_value=True),
                patch.object(cloud_bot, "load_saved_projects", return_value=[project]),
                patch.object(cloud_bot, "download_site_from_supabase", return_value="<html>old</html>"),
                patch.object(cloud_bot, "upload_site_to_supabase") as upload,
                patch.object(cloud_bot, "write_site_file_atomic") as write_local,
                patch.object(cloud_bot, "save_saved_projects", side_effect=RuntimeError("metadata unavailable")),
            ):
                await cloud_bot.tg_edit_preview_callback(update, None)
                self.assertEqual(
                    upload.call_args_list,
                    [call("app_rollback1", "<html>new</html>"), call("app_rollback1", "<html>old</html>")],
                )
                write_local.assert_called_once_with("app_rollback1", "<html>old</html>")
                self.assertTrue(draft["saving"] is False)
                self.assertIn("Could not complete the update", FakeQuery.edit_message_text.await_args.args[0])
        finally:
            cloud_bot.EDIT_PREVIEW_DRAFTS.pop("rollback-token", None)


class TelegramWebhookEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._previous_ready = cloud_bot.telegram_service_ready
        cloud_bot.telegram_service_ready = True

    def tearDown(self):
        cloud_bot.telegram_service_ready = self._previous_ready

    def make_request(self, body=b'{"update_id":123}', secret="test-webhook-secret"):
        from starlette.requests import Request

        headers = [(b"content-type", b"application/json")]
        if secret is not None:
            headers.append((b"x-telegram-bot-api-secret-token", secret.encode("ascii")))

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": cloud_bot.TELEGRAM_WEBHOOK_PATH,
            "headers": headers,
            "query_string": b"",
            "server": ("testserver", 443),
            "client": ("127.0.0.1", 12345),
            "scheme": "https",
        }
        return Request(scope, receive)

    async def test_webhook_rejects_requests_when_mode_is_not_enabled(self):
        with patch.object(cloud_bot, "TELEGRAM_UPDATE_MODE", "polling"):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.telegram_webhook(self.make_request())
        self.assertEqual(raised.exception.status_code, 404)

    async def test_webhook_rejects_invalid_secret_without_queueing_update(self):
        from unittest.mock import AsyncMock
        app = type("App", (), {"bot": object(), "update_queue": AsyncMock()})()
        with patch.object(cloud_bot, "TELEGRAM_UPDATE_MODE", "webhook"), \
             patch.object(cloud_bot, "TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret"), \
             patch.object(cloud_bot, "tg_app_global", app):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.telegram_webhook(self.make_request(secret="wrong-secret"))
        self.assertEqual(raised.exception.status_code, 403)
        app.update_queue.put.assert_not_awaited()

    async def test_webhook_parses_and_queues_valid_update(self):
        from unittest.mock import AsyncMock
        update = type("Update", (), {"update_id": 123})()
        app = type("App", (), {"bot": object(), "update_queue": AsyncMock()})()
        with patch.object(cloud_bot, "TELEGRAM_UPDATE_MODE", "webhook"), \
             patch.object(cloud_bot, "TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret"), \
             patch.object(cloud_bot, "tg_app_global", app), \
             patch.object(cloud_bot.Update, "de_json", return_value=update) as parse_update:
            response = await cloud_bot.telegram_webhook(self.make_request())
        self.assertEqual(response, {"ok": True})
        parse_update.assert_called_once_with({"update_id": 123}, app.bot)
        app.update_queue.put.assert_awaited_once_with(update)

    async def test_webhook_rejects_malformed_update_missing_required_field(self):
        from unittest.mock import AsyncMock
        app = type("App", (), {"bot": object(), "update_queue": AsyncMock()})()
        with (
            patch.object(cloud_bot, "TELEGRAM_UPDATE_MODE", "webhook"),
            patch.object(cloud_bot, "TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret"),
            patch.object(cloud_bot, "tg_app_global", app),
            patch.object(cloud_bot.Update, "de_json", side_effect=KeyError("update_id")),
        ):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.telegram_webhook(self.make_request())
        self.assertEqual(raised.exception.status_code, 400)
        app.update_queue.put.assert_not_awaited()

    async def test_webhook_rejects_invalid_json(self):
        from unittest.mock import AsyncMock
        app = type("App", (), {"bot": object(), "update_queue": AsyncMock()})()
        with patch.object(cloud_bot, "TELEGRAM_UPDATE_MODE", "webhook"), \
             patch.object(cloud_bot, "TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret"), \
             patch.object(cloud_bot, "tg_app_global", app):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.telegram_webhook(self.make_request(body=b"not-json"))
        self.assertEqual(raised.exception.status_code, 400)
        app.update_queue.put.assert_not_awaited()

    async def test_webhook_rejects_oversized_payload(self):
        from unittest.mock import AsyncMock
        app = type("App", (), {"bot": object(), "update_queue": AsyncMock()})()
        with patch.object(cloud_bot, "TELEGRAM_UPDATE_MODE", "webhook"), \
             patch.object(cloud_bot, "TELEGRAM_WEBHOOK_SECRET", "test-webhook-secret"), \
             patch.object(cloud_bot, "tg_app_global", app):
            with self.assertRaises(cloud_bot.HTTPException) as raised:
                await cloud_bot.telegram_webhook(self.make_request(body=b"x" * 1_048_577))
        self.assertEqual(raised.exception.status_code, 413)
        app.update_queue.put.assert_not_awaited()
