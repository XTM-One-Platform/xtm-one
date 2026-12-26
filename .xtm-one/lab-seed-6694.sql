update ctem_cases
set remediation_kind = 'patch', state = case when state in ('mitigated', 'closed') then 'new' else state end,
    title = 'Upgrade 3 devices to macOS 26.7.1', product_label = 'macOS',
    fixed_version = null, fixed_versions = '{"macOS": ["26.7.3", "27.2.1"]}'
where title = 'Upgrade Apache Tomcat to a fixed version';
select id, title, state, remediation_kind, fixed_versions from ctem_cases;
