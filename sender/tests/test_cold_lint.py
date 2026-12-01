import unittest

from helpers import BODY, Sandbox
import cold_lint as L
import cold_template as T
import send as S

GOOD = ("Hi Sam,\n\nSaw Acme Handyman Services recommended on Nextdoor in Springfield, but I couldn't find a website for you.\n\n"
        "So my partner {PARTNER} and I already built a full website for Acme Handyman Services. It lists your home "
        "repairs and has your phone number to tap and call.\n\nWant me to send you the link, or show you on a quick "
        "10-minute call?\n\nIf it's not for you, no worries.")
SUBJ = "acme handyman site"


def errs(body=GOOD, subject=SUBJ):
    return L.lint_draft({"subject": subject, "body": body})[0]


class FirstEmailRules(unittest.TestCase):
    def test_good_draft_passes(self):
        e, w = L.lint_draft({"subject": SUBJ, "body": GOOD})
        self.assertEqual((e, w), ([], []))

    def test_fixture_body_passes(self):
        self.assertEqual(L.lint_draft({"subject": "test biz site", "body": BODY.format(b="Test Biz 1", city="Atlanta")})[0], [])

    def test_no_greeting_is_fine(self):
        self.assertEqual(errs(GOOD.split("\n\n", 1)[1]), [])

    def test_word_count_limit(self):
        long_body = GOOD.replace("It lists", "It lists " + "really " * 30 + "all of")
        self.assertTrue(any("words (max 90)" in e for e in errs(long_body)))
        self.assertLessEqual(L.word_count(GOOD), 90)

    def test_em_and_en_dash(self):
        self.assertTrue(any("dash" in e for e in errs(GOOD.replace("Saw", "Saw \u2014 ", 1))))
        self.assertTrue(any("dash" in e for e in errs(GOOD.replace("10-minute", "10\u201315 minute"))))

    def test_hey_there_and_other_greetings(self):
        for g in ("Hey there,", "Hello,", "Hi there,", "Dear Owner,", "Hey Sam,"):
            self.assertTrue(errs(g + "\n\n" + GOOD.split("\n\n", 1)[1]), g)

    def test_preview_and_site_nouns(self):
        for w in ("preview", "mockup", "concept", "demo", "sample site"):
            self.assertTrue(any("banned" in e for e in errs(GOOD.replace("full website for", "full %s for" % w, 1))), w)

    def test_price_and_negotiable(self):
        for t in ("It costs $999.99.", "We can work out a price.", "Pricing is simple.", "It's free.", "No obligation.",
                  "Happy to do an audit."):
            self.assertTrue(errs(GOOD + " " + t), t)

    def test_banned_ai_words_tip_38(self):
        for w in ("delve", "leverage", "seamless", "unlock", "synergy", "circle back", "impressive", "stood out",
                  "love what you're doing", "I couldn't help but notice", "I noticed", "came across", "I saw",
                  "Hope this finds you well", "I'll be brief"):
            self.assertTrue(errs(GOOD.replace("It lists", w + ". It lists")), w)

    def test_links_domains_linkedin(self):
        for t in ("https://x.com/a", "www.shop.com", "mnmwebsitesforyou.com", "their-site.com", "linkedin.com/in/x",
                  "calendly.com/mike", "zoom.us/j/1"):
            self.assertTrue(errs(GOOD + "\n" + t), t)

    def test_no_signature_footer_or_optout_in_body(self):
        self.assertTrue(errs(GOOD + "\n\nBest,\nMichael"))
        self.assertTrue(errs(GOOD + '\n\nNot interested? Reply "no thanks"'))

    def test_one_question_one_ask(self):
        self.assertTrue(any("exactly one question" in e for e in errs(GOOD.replace("website for you.", "website for you?"))))

    def test_must_say_already_built_full_website_and_easy_out(self):
        self.assertTrue(errs(GOOD.replace("already built a full website", "built a site")))
        self.assertTrue(errs(GOOD.replace("If it's not for you, no worries.", "Thanks.")))

    def test_opens_with_we_rejected(self):
        self.assertTrue(errs("We built a full website. " + GOOD.split("\n\n", 1)[1].replace("Saw", "so we saw")))

    def test_leftover_placeholders(self):
        self.assertTrue(errs(GOOD.replace("Springfield", "[City]")))
        self.assertTrue(errs(GOOD.replace("Springfield", "{CITY}")))
        self.assertEqual(errs(GOOD), [])        # {PARTNER} itself is the one allowed token

    def test_must_be_first_person_I(self):
        self.assertTrue(errs(GOOD.replace("my partner {PARTNER} and I already", "we already").replace("I couldn't", "we couldn't")))

    def test_exclamation(self):
        self.assertTrue(errs(GOOD.replace("no worries.", "no worries!")))

    def test_business_name_with_a_banned_word_is_ok(self):
        d = {"subject": "free state plumbing site", "business": "Free State Plumbing Solutions",
             "body": GOOD.replace("Acme Handyman Services", "Free State Plumbing Solutions")}
        self.assertEqual(L.lint_draft(d)[0], [])
        d["body"] = d["body"].replace("It lists", "It's free. It lists")
        self.assertTrue(L.lint_draft(d)[0])

    def test_reading_level_is_low(self):
        self.assertLess(L.reading_grade(GOOD), 6.5)


class SubjectRules(unittest.TestCase):
    def test_good(self):
        for s in ("ambriel maintenance site", "Ambriel maintenance site", "acme handyman site", "fairburn site"):
            self.assertEqual(L.lint_subject(s), [], s)

    def test_bad(self):
        for s in ("site", "Website idea for Ambriel Maintenance", "Ambriel Maintenance Site", "quick question?",
                  "3 ideas!", "ambriel site 2", "ambriel maintenance hvac company site", "your preview", "Free site"):
            self.assertTrue(L.lint_subject(s), s)


class FollowupAndRendered(unittest.TestCase):
    def test_texts_pass(self):
        for step, t in T.FOLLOWUP_TEXTS.items():
            self.assertEqual(L.lint_followup("Re: acme handyman site", t, step)[0], [], t)

    def test_followup_rules(self):
        self.assertTrue(L.lint_followup("acme handyman site", "Happy to text you the link.", 1)[0])   # not a Re:
        for bad in ("Just checking in on this.", "Bumping this up.", "Hey there, still interested?",
                    "Happy to help \u2014 text me.", "See https://x.com", "Following up on my note."):
            self.assertTrue(L.lint_followup("Re: x site", bad, 1)[0], bad)

    def test_rendered_allows_only_plain_domain_once(self):
        ok = "text\n\nMichael Abate\nM&M Websites, Union City, GA\nmnmwebsitesforyou.com\n\n3379 Aztec Rd"
        self.assertEqual(L.lint_rendered(ok), [])
        self.assertTrue(L.lint_rendered(ok + "\nhttps://mnmwebsitesforyou.com"))
        self.assertTrue(L.lint_rendered(ok + "\nlinkedin.com/in/x"))
        self.assertTrue(L.lint_rendered(ok + "\nan \u2014 dash"))


class Personas(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(T.persona_for({"address": "michael@a.com"})["name"], "Michael Abate")
        self.assertEqual(T.persona_for({"address": "team@a.com"})["name"], "Michael Abate")
        self.assertEqual(T.persona_for({"address": "winston@a.com"})["name"], "Winston Moore")

    def test_rendered_messages_per_inbox(self):
        sb = Sandbox()
        try:
            cfg = S.Config(sb.cfg_path)
            item = {"to": "o@x.com", "subject": SUBJ, "body": GOOD, "business": "B", "state": "GA"}
            from datetime import datetime, timezone
            now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
            m = S.build_message(item, {"address": "winston@spare1.com", "from_name": "Winston Moore"}, cfg, now).get_content()
            self.assertIn("my partner Michael and I", m)
            self.assertIn("\nWinston Moore\nM&M Websites, Georgia\nmnmwebsitesforyou.com\n", m)
            m = S.build_message(item, {"address": "team@spare1.com", "from_name": "Michael at M&M Websites"}, cfg, now).get_content()
            self.assertIn("my partner Winston and I", m)
            self.assertIn("\nMichael Abate\nM&M Websites, Union City, GA\n", m)
            self.assertNotIn("{PARTNER}", m)
            self.assertEqual(L.lint_rendered(m), [])
        finally:
            sb.cleanup()


LEAD = {"business_name": "Acme Handyman Services", "owner_first_name": "Sam", "email": "sam@example.com",
        "email_source_url": "https://nextdoor.com/pages/acme-handyman-services-springfield-ga/",
        "phone": "(555) 010-0000", "city": "Springfield", "state": "GA", "industry": "handyman", "website_status": "none",
        "services": "Home repairs, interior/exterior trim, leveling patio stones and walkways, mailbox installs, light landscaping",
        "opportunity": "Highly recommended on Nextdoor but no website.", "email_status": "queued"}


class Builder(unittest.TestCase):
    def test_builds_a_clean_draft_from_real_fields(self):
        d = T.make_first_email(LEAD)
        self.assertEqual(d["subject"], "acme handyman site")
        self.assertTrue(d["body"].startswith("Hi Sam,\n\nSaw Acme Handyman Services recommended on Nextdoor in Springfield, but I couldn't find a website for you."))
        self.assertEqual(L.lint_draft(d), ([], []))

    def test_no_name_means_no_greeting_and_no_praise_unless_in_data(self):
        d = T.make_first_email(dict(LEAD, owner_first_name="", opportunity="Nextdoor only, no website found."))
        self.assertTrue(d["body"].startswith("Saw Acme Handyman Services on Nextdoor in Springfield"))
        self.assertNotIn("recommended", d["body"])

    def test_broken_and_social_only_facts(self):
        self.assertIn("doesn't load", T.make_first_email(dict(LEAD, website_status="broken (site did not load)"))["body"])
        self.assertIn("only find social pages", T.make_first_email(dict(LEAD, website_status="social-only"))["body"])

    def test_refuses_to_guess(self):
        for st in ("weak", "outdated", ""):
            with self.assertRaises(T.NeedsReview):
                T.make_first_email(dict(LEAD, website_status=st))
        with self.assertRaises(T.NeedsReview):
            T.make_first_email(dict(LEAD, city=""))

    def test_subject_fallbacks(self):
        self.assertEqual(T.make_subject(dict(business_name="A1 Plumbing", city="Fairburn")), "fairburn site")
        self.assertEqual(T.make_subject(dict(business_name="Great Works Heating & Air Co LLC")), "great works heating site")

    def test_messy_services_fall_back_to_trade(self):
        d = T.make_first_email(dict(LEAD, industry="HVAC", services="Premium home maintenance and repairs for residential and light commercial systems, with 25+ years of experience"))
        self.assertIn("It lists your HVAC work", d["body"])
        self.assertNotIn("25", d["body"])


if __name__ == "__main__":
    unittest.main()
