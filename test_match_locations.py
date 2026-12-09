"""Tests for match_locations.py. Run with:  python3 -m unittest -v

Small made-up CRM and website data, one case per bucket and per rule.
"""
import copy
import unittest

import match_locations as m

BH = "P-BH"
PARENTS = [
    {"account_id": BH, "name": m.BELLHAVEN_PARENT_NAME, "parent_id": "", "parent_name": "",
     "billing_street": "", "billing_city": "", "billing_state": "", "billing_zip": "", "care_type": "",
     "status": "Active", "phone": "", "lifetime_revenue": "0", "outstanding_ar": "0",
     "chow_current_account": "", "duplicate_of_account": "", "note": ""},
    {"account_id": "P-CT", "name": "Cedar Trail Communities (Parent Account)", "parent_id": "", "parent_name": "",
     "billing_street": "", "billing_city": "", "billing_state": "", "billing_zip": "", "care_type": "",
     "status": "Active", "phone": "", "lifetime_revenue": "0", "outstanding_ar": "0",
     "chow_current_account": "", "duplicate_of_account": "", "note": ""},
]


def account(account_id, name, street, city, state, zip_code, parent=BH, status="Active", rev="0", ar="0",
            care="Assisted Living"):
    parent_name = {BH: m.BELLHAVEN_PARENT_NAME, "P-CT": "Cedar Trail Communities (Parent Account)", "": ""}[parent]
    return {"account_id": account_id, "name": name, "parent_id": parent, "parent_name": parent_name,
            "billing_street": street, "billing_city": city, "billing_state": state, "billing_zip": zip_code,
            "care_type": care, "status": status, "phone": "", "lifetime_revenue": rev, "outstanding_ar": ar,
            "chow_current_account": "", "duplicate_of_account": "", "note": ""}


def site(name, street, city, state, zip_code, care="Assisted Living"):
    slug = name.lower().replace(" ", "-")
    return {"name": name, "street": street, "city": city, "state": state, "zip": zip_code,
            "care_offerings": care, "phone": "(555) 010-0000", "administrator": "",
            "source_url": f"http://site/communities/{slug}"}


def run(website, accounts, contacts=()):
    proposals, diagnostics = m.build_proposals(website, PARENTS + accounts, list(contacts))
    return {(p["location"] or p["account_name"]): p for p in proposals}, proposals, diagnostics


class NormalizingTests(unittest.TestCase):
    def test_streets_ignore_abbreviations(self):
        self.assertEqual(m.norm_street("199 Barks Rd W"), m.norm_street("199 Barks Road West"))
        self.assertEqual(m.norm_street("1250 NW Franklin Street"), m.norm_street("1250 Northwest Franklin St"))

    def test_po_box_is_not_a_street(self):
        self.assertIsNone(m.norm_street("PO Box 517"))
        self.assertIsNone(m.norm_street("P.O. Box 9"))

    def test_name_relations(self):
        self.assertEqual(m.name_relation("The Arbors at Bellhaven - Dayton", "Arbors at Bellhaven Dayton"), "same")
        self.assertEqual(m.name_relation("Bellhaven Rehabilitation & Nursing of Grove City",
                                         "Bellhaven Rehab and Nursing of Grove City"), "same")
        self.assertEqual(m.name_relation("Bellhaven Healthcare Centre of Ashland",
                                         "Bellhaven Health Care Center of Ashland"), "same")
        self.assertEqual(m.name_relation("Bellhaven at Sycamore Ridge", "Bellhaven of Sycamore Ridge"), "same")
        self.assertEqual(m.name_relation("Bellhaven of Port Clinton", "Harborview Nursing & Rehab of Port Clinton"),
                         "different")


class BucketTests(unittest.TestCase):
    def test_confident_match_despite_formatting_differences(self):
        by, _, _ = run([site("Bellhaven of Dayton", "10 Main Ave", "Dayton", "OH", "45406")],
                       [account("A1", "Bellhaven of Dayton", "10 Main Avenue", "Dayton", "OH", "45406")])
        p = by["Bellhaven of Dayton"]
        self.assertEqual(p["bucket"], m.CONFIDENT)
        self.assertFalse(p["action_required"])
        self.assertEqual(p["changes"], [])

    def test_wrong_parent_without_ar_is_moved_directly(self):
        by, _, _ = run([site("Bellhaven of Lima", "5 Oak St", "Lima", "OH", "45801")],
                       [account("A1", "Bellhaven of Lima", "5 Oak Street", "Lima", "OH", "45801",
                                parent="P-CT", rev="47000", ar="0")])
        p = by["Bellhaven of Lima"]
        self.assertEqual(p["bucket"], m.FIX)
        fields = p["changes"][0]["fields"]
        self.assertEqual(fields["parent_id"], BH)
        self.assertIn("note", fields)
        self.assertEqual(len(p["changes"]), 1)

    def test_no_parent_is_set_directly(self):
        by, _, _ = run([site("Bellhaven Meadows", "1 Elm St", "Findlay", "OH", "45840")],
                       [account("A1", "Bellhaven Meadows", "1 Elm St", "Findlay", "OH", "45840", parent="")])
        self.assertEqual(by["Bellhaven Meadows"]["changes"][0]["fields"]["parent_id"], BH)

    def test_billing_rule_creates_new_account_and_leaves_old_one_alone(self):
        by, _, _ = run([site("Bellhaven of Tiffin", "7 Pine Rd", "Tiffin", "OH", "44883")],
                       [account("A1", "Bellhaven of Tiffin", "7 Pine Road", "Tiffin", "OH", "44883",
                                parent="P-CT", rev="84000", ar="12400")])
        p = by["Bellhaven of Tiffin"]
        self.assertEqual(p["bucket"], m.FIX)
        create, update = p["changes"]
        self.assertEqual(create["op"], "create_account")
        self.assertEqual(create["fields"]["parent_id"], BH)
        self.assertEqual(update["account_id"], "A1")
        self.assertEqual(update["fields"], {"chow_current_account": "@new_account"},
                         "the old account may only get chow_current_account: nothing else")

    def test_outdated_name_at_same_address_is_renamed(self):
        by, _, _ = run([site("Bellhaven of Chagrin Falls", "9 Lake Dr", "Chagrin Falls", "OH", "44022")],
                       [account("A1", "Riverbend Manor Care Center", "9 Lake Drive", "Chagrin Falls", "OH", "44022")])
        p = by["Bellhaven of Chagrin Falls"]
        self.assertEqual(p["bucket"], m.FIX)
        self.assertEqual(p["changes"][0]["fields"]["name"], "Bellhaven of Chagrin Falls")

    def test_zip_typo_is_proposed_as_a_fix(self):
        by, _, _ = run([site("Bellhaven of Portsmouth", "2222 Gallia St", "Portsmouth", "OH", "45662")],
                       [account("A1", "Bellhaven of Portsmouth", "2222 Gallia St", "Portsmouth", "OH", "45626")])
        self.assertEqual(by["Bellhaven of Portsmouth"]["changes"][0]["fields"]["billing_zip"], "45662")

    def test_inactive_account_still_on_website_is_reactivated(self):
        by, _, _ = run([site("Bellhaven of Lima", "5 Oak St", "Lima", "OH", "45801")],
                       [account("A1", "Bellhaven of Lima", "5 Oak St", "Lima", "OH", "45801", status="Inactive")])
        self.assertEqual(by["Bellhaven of Lima"]["changes"][0]["fields"]["status"], "Active")

    def test_missing_location_gets_a_new_account_under_bellhaven(self):
        by, _, _ = run([site("Bellhaven of Batavia", "2000 Hospital Dr", "Batavia", "OH", "45103",
                             "Memory Support")], [])
        p = by["Bellhaven of Batavia"]
        self.assertEqual(p["bucket"], m.NEW)
        fields = p["changes"][0]["fields"]
        self.assertEqual((fields["parent_id"], fields["care_type"]), (BH, "Memory Care"))
        self.assertFalse(p["needs_decision"])

    def test_same_city_and_zip_but_different_street_warns_instead_of_matching(self):
        by, _, _ = run([site("Bellhaven at Union Square", "118 Union Square Dr", "Newark", "OH", "43054")],
                       [account("A1", "Union Square Senior Living", "240 Market St", "Newark", "OH", "43054",
                                parent="P-CT")])
        p = by["Bellhaven at Union Square"]
        self.assertEqual(p["bucket"], m.NEW)
        self.assertTrue(p["needs_decision"])
        self.assertEqual(p["confidence"], "low")
        self.assertTrue(any("Possible existing account" in line for line in p["evidence"]))

    def test_bellhaven_child_missing_from_website_is_flagged_not_deactivated(self):
        by, _, _ = run([], [account("A1", "Bellhaven of Coldwater", "1 A St", "Coldwater", "MI", "49036")])
        p = by["Bellhaven of Coldwater"]
        self.assertEqual(p["bucket"], m.GONE)
        self.assertEqual(p["changes"][0]["fields"]["status"], "Needs Review")

    def test_gone_account_with_billing_history_needs_a_decision(self):
        by, _, _ = run([], [account("A1", "Bellhaven of Sandusky", "1 A St", "Sandusky", "OH", "44870",
                                    rev="130000", ar="5200")])
        self.assertTrue(by["Bellhaven of Sandusky"]["needs_decision"])

    def test_gone_account_already_inactive_needs_no_change(self):
        by, _, _ = run([], [account("A1", "Bellhaven of Coldwater", "1 A St", "Coldwater", "MI", "49036",
                                    status="Inactive")])
        self.assertFalse(by["Bellhaven of Coldwater"]["action_required"])

    def test_other_companys_account_in_same_city_is_left_alone(self):
        _, proposals, diagnostics = run(
            [site("Bellhaven of Dayton", "10 Main Ave", "Dayton", "OH", "45406")],
            [account("A1", "Bellhaven of Dayton", "10 Main Ave", "Dayton", "OH", "45406"),
             account("A2", "Competitor Care", "99 Other Rd", "Dayton", "OH", "45410", parent="P-CT")])
        self.assertEqual([p["bucket"] for p in proposals], [m.CONFIDENT])
        # different ZIP: not even a weak match, so it is neither claimed nor mentioned
        self.assertFalse(any("Left alone" in line for line in proposals[0]["evidence"]))


class DuplicateTests(unittest.TestCase):
    def test_survivor_has_billing_history_and_loser_is_marked_inactive(self):
        by, proposals, _ = run(
            [site("Bellhaven of Monroe", "3 Gull Rd", "Monroe", "MI", "48161")],
            [account("A1", "Bellhaven of Monroe", "3 Gull Rd", "Monroe", "MI", "48161"),
             account("A2", "Monroe Gardens", "3 Gull Road", "Monroe", "MI", "48161", parent="P-CT",
                     rev="5000", ar="0")])
        dup = next(p for p in proposals if p["bucket"] == m.DUP)
        self.assertEqual(dup["account_id"], "A2", "the copy under Bellhaven survives, even against billing history")
        self.assertEqual(dup["changes"][0]["fields"]["duplicate_of_account"], "A1")
        self.assertEqual(dup["changes"][0]["fields"]["status"], "Inactive")
        self.assertTrue(dup["needs_decision"], "a losing copy with billing history still needs a person to confirm")

    def test_copy_under_bellhaven_survives(self):
        _, proposals, _ = run(
            [site("Bellhaven Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162")],
            [account("A1", "Cedar Trail of Monroe", "750 Stewart Road", "Monroe", "MI", "48162", parent="P-CT"),
             account("A2", "Bellhaven Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162")])
        dup = next(p for p in proposals if p["bucket"] == m.DUP)
        self.assertEqual(dup["changes"][0]["fields"]["duplicate_of_account"], "A2")
        self.assertFalse(dup["needs_decision"])
        self.assertIn("likely acquired", dup["note"])

    def test_identical_copies_need_a_human_decision(self):
        _, proposals, _ = run(
            [site("Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867")],
            [account("A1", "Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867"),
             account("A2", "Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867")])
        dup = next(p for p in proposals if p["bucket"] == m.DUP)
        self.assertTrue(dup["needs_decision"])

    def test_no_parent_beats_another_company_when_neither_is_bellhaven(self):
        _, proposals, _ = run(
            [site("Bellhaven of Kettering", "3313 Wilmington Pike", "Kettering", "OH", "45429")],
            [account("A1", "Kettering Care Centre", "3313 Wilmington Pike", "Kettering", "OH", "45429", parent="P-CT"),
             account("A2", "Kettering Nursing & Rehabilitation", "3313 Wilmington Pike", "Kettering", "OH", "45429",
                     parent="")])
        dup = next(p for p in proposals if p["bucket"] == m.DUP)
        self.assertEqual(dup["account_id"], "A1")
        self.assertFalse(dup["needs_decision"])
        fix = next(p for p in proposals if p["bucket"] == m.FIX)
        self.assertEqual(fix["account_id"], "A2", "the kept record is the one moved under Bellhaven")

    def test_identical_copies_keep_the_one_written_like_the_website(self):
        _, proposals, _ = run(
            [site("Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867")],
            [account("A1", "Bellhaven of Owosso", "1 Main Street", "Owosso", "MI", "48867"),
             account("A2", "Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867")])
        dup = next(p for p in proposals if p["bucket"] == m.DUP)
        self.assertEqual(dup["changes"][0]["fields"]["duplicate_of_account"], "A2")

    def test_loser_with_billing_history_needs_a_decision(self):
        _, proposals, _ = run(
            [site("Bellhaven of Monroe", "3 Gull Rd", "Monroe", "MI", "48161")],
            [account("A1", "Bellhaven of Monroe", "3 Gull Rd", "Monroe", "MI", "48161", rev="100", ar="0"),
             account("A2", "Monroe Gardens", "3 Gull Road", "Monroe", "MI", "48161", parent="P-CT", rev="5", ar="0")])
        self.assertTrue(next(p for p in proposals if p["bucket"] == m.DUP)["needs_decision"])

    def test_contacts_break_a_tie_without_calling_it_clear(self):
        contacts = [{"contact_id": "C1", "account_id": "A2"}]
        _, proposals, _ = run(
            [site("Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867")],
            [account("A1", "Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867"),
             account("A2", "Bellhaven of Owosso", "1 Main St", "Owosso", "MI", "48867")], contacts)
        dup = next(p for p in proposals if p["bucket"] == m.DUP)
        self.assertEqual(dup["account_id"], "A1", "the copy with more contacts survives")
        self.assertFalse(dup["needs_decision"])


class SafetyTests(unittest.TestCase):
    WEBSITE = [site("Bellhaven of Lima", "5 Oak St", "Lima", "OH", "45801"),
               site("Bellhaven of Batavia", "2000 Hospital Dr", "Batavia", "OH", "45103")]
    ACCOUNTS = [account("A1", "Bellhaven of Lima", "5 Oak St", "Lima", "OH", "45801", parent="P-CT"),
                account("A2", "Bellhaven of Coldwater", "1 A St", "Coldwater", "MI", "49036")]

    def test_every_website_location_lands_in_exactly_one_matched_bucket(self):
        _, proposals, _ = run(self.WEBSITE, self.ACCOUNTS)
        located = [p["location"] for p in proposals if p["bucket"] != m.GONE and p["bucket"] != m.DUP]
        self.assertEqual(sorted(located), sorted(w["name"] for w in self.WEBSITE))

    def test_proposal_ids_are_unique_and_stable_across_runs_and_input_order(self):
        _, first, _ = run(self.WEBSITE, self.ACCOUNTS)
        _, second, _ = run(list(reversed(self.WEBSITE)), list(reversed(self.ACCOUNTS)))
        ids = [p["proposal_id"] for p in first]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids, [p["proposal_id"] for p in second])

    def test_inputs_are_not_modified(self):
        website, accounts = copy.deepcopy(self.WEBSITE), copy.deepcopy(PARENTS + self.ACCOUNTS)
        m.build_proposals(website, accounts, [])
        self.assertEqual(website, self.WEBSITE)
        self.assertEqual(accounts, PARENTS + self.ACCOUNTS)

    def test_only_valid_status_values_are_ever_proposed(self):
        _, proposals, _ = run(self.WEBSITE, self.ACCOUNTS)
        for p in proposals:
            for change in p["changes"]:
                status = change["fields"].get("status")
                self.assertIn(status, (None, "Active", "Inactive", "Needs Review"))

    def test_resolved_state_produces_no_proposals_to_act_on(self):
        fixed = [account("A1", "Bellhaven of Lima", "5 Oak St", "Lima", "OH", "45801"),
                 account("A3", "Bellhaven of Batavia", "2000 Hospital Dr", "Batavia", "OH", "45103")]
        _, proposals, _ = run(self.WEBSITE, fixed)
        self.assertEqual([p for p in proposals if p["action_required"]], [])


class SoldCommunityTests(unittest.TestCase):
    """Gone from the Bellhaven website, but another company's account is at the same address."""
    SITE = [site("Bellhaven of Echo", "5 Echo St", "Echoville", "OH", "44005")]

    def gone(self, accounts):
        _, proposals, _ = run(self.SITE, [account("ECHO", "Bellhaven of Echo", "5 Echo St", "Echoville", "OH", "44005")]
                              + accounts)
        return next(p for p in proposals if p["bucket"] == m.GONE)

    def test_revenue_and_ar_link_chow_to_the_new_owner(self):
        p = self.gone([account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870",
                               rev="130000", ar="5200"),
                       account("NEW", "Millstone Care of Sandusky", "2715 Columbus Avenue", "Sandusky", "OH", "44870",
                               parent="P-CT")])
        fields = p["changes"][0]["fields"]
        self.assertEqual(p["account_id"], "OLD")
        self.assertEqual(fields["chow_current_account"], "NEW")
        self.assertNotIn("parent_id", fields, "billing rule: the old account keeps its parent")
        self.assertNotIn("status", fields, "the old account is left as is")
        self.assertIn("same address", " ".join(p["evidence"]))

    def test_no_billing_marks_it_a_duplicate_of_the_new_owner(self):
        p = self.gone([account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870"),
                       account("NEW", "Millstone Care of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870",
                               parent="P-CT")])
        self.assertEqual(p["changes"][0]["fields"]["duplicate_of_account"], "NEW")
        self.assertEqual(p["changes"][0]["fields"]["status"], "Inactive")

    def test_revenue_without_ar_is_not_a_chow(self):
        p = self.gone([account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", rev="9000"),
                       account("NEW", "Millstone Care of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870",
                               parent="P-CT")])
        self.assertIn("duplicate_of_account", p["changes"][0]["fields"])

    def test_nobody_else_at_the_address_stays_needs_review(self):
        p = self.gone([account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870")])
        self.assertEqual(p["changes"][0]["fields"]["status"], "Needs Review")

    def test_two_possible_new_owners_stays_needs_review(self):
        p = self.gone([account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870"),
                       account("N1", "Millstone Care of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", parent="P-CT"),
                       account("N2", "Lakeview of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", parent="P-CT")])
        self.assertEqual(p["changes"][0]["fields"]["status"], "Needs Review")

    def test_an_independent_account_at_the_address_is_not_treated_as_a_buyer(self):
        p = self.gone([account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870"),
                       account("IND", "Sandusky Care", "2715 Columbus Ave", "Sandusky", "OH", "44870", parent="")])
        self.assertEqual(p["changes"][0]["fields"]["status"], "Needs Review")

    def test_once_linked_it_is_not_proposed_again(self):
        old = account("OLD", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", rev="1", ar="1")
        old["chow_current_account"] = "NEW"
        _, proposals, _ = run(self.SITE, [old, account("NEW", "Millstone Care of Sandusky", "2715 Columbus Ave",
                                                       "Sandusky", "OH", "44870", parent="P-CT")])
        self.assertFalse([p for p in proposals if p["account_id"] in ("OLD", "NEW") and p["action_required"]])


if __name__ == "__main__":
    unittest.main()
