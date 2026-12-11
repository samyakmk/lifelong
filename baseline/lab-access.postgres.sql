GRANT USAGE ON SCHEMA public TO lifelong_lab_staff;
GRANT SELECT (id, name, email, created_at) ON members TO lifelong_lab_staff;
GRANT SELECT ON intakes, consents, draw_centers, appointments TO lifelong_lab_staff;
GRANT SELECT (id, member_id, amount_cents, status) ON purchases TO lifelong_lab_staff;
GRANT SELECT, UPDATE (status, collected_at) ON orders TO lifelong_lab_staff;
GRANT SELECT, INSERT, UPDATE (published_at) ON reports TO lifelong_lab_staff;
GRANT USAGE ON SEQUENCE reports_id_seq TO lifelong_lab_staff;
GRANT SELECT, INSERT ON report_measurements, lab_kits, lab_imports, lab_audit_events TO lifelong_lab_staff;

REVOKE ALL ON lab_kits, lab_imports, lab_audit_events FROM lifelong_app;
GRANT SELECT (order_id) ON lab_kits, lab_imports TO lifelong_app;
GRANT SELECT (order_id, action) ON lab_audit_events TO lifelong_app;
