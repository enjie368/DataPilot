DROP USER IF EXISTS 'datapilot_ro'@'localhost';
CREATE USER 'datapilot_ro'@'localhost' IDENTIFIED BY 'Datapilot_ro_2026';
GRANT SELECT ON datapilot_dw.* TO 'datapilot_ro'@'localhost';
