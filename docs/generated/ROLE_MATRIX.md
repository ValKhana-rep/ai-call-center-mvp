# Role and permission matrix

Generated from role_matrix.json; do not edit. Regenerate with `node scripts/render_role_matrix.mjs`.

| Principal | Surface | Target | Action | Expected | Status |
| --- | --- | --- | --- | --- | --- |
| Guest A (HD Customer) | HD Ticket | ticket_a | read | allow | enforced |
| Guest A (HD Customer) | HD Ticket | ticket_a | list | allow | enforced |
| Guest A (HD Customer) | HD Ticket | ticket_b | read | deny | enforced |
| Guest A (HD Customer) | HD Ticket | ticket_b | list | deny | enforced |
| Guest A (HD Customer) | Comment | comment_a | read | deny | enforced |
| Guest A (HD Customer) | Comment | comment_b | read | deny | enforced |
| Guest A (HD Customer) | Comment | comment_b | list | deny | enforced |
| Guest A (HD Customer) | Contact | contact_b | read | deny | enforced |
| Guest A (HD Customer) | Contact | contact_b | list | deny | enforced |
| Guest A (HD Customer) | TP Call Log | tp_call_log | read | deny | enforced |
| Guest A (HD Customer) | CRM Call Log | crm_call_log | read | deny | enforced |
| Guest A (HD Customer) | Appointment | appointment | read | deny | enforced |
| Guest A (HD Customer) | Event | event | read | deny | enforced |
| Guest A (HD Customer) | Event Participants | event_participant | read | deny | enforced |
| Guest A (HD Customer) | Event Participants | event_participant | list | deny | enforced |
| Guest A (HD Customer) | ToDo | todo | read | deny | enforced |
| Guest B (HD Customer) | HD Ticket | ticket_b | read | allow | enforced |
| Guest B (HD Customer) | HD Ticket | ticket_b | list | allow | enforced |
| Guest B (HD Customer) | HD Ticket | ticket_a | read | deny | enforced |
| Guest B (HD Customer) | HD Ticket | ticket_a | list | deny | enforced |
| Guest B (HD Customer) | Comment | comment_a | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_a | read | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_a | write | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_a | list | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_b | read | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_other | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_other | write | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_other | list | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_a | join_call | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | HD Ticket | ticket_a | escalation_recipient | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | Comment | comment_a | read | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | Comment | comment_b | read | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | ToDo | todo | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | Appointment | appointment | read | allow | enforced |
| D-05 Front Desk Agent (Agent, team FD) | Appointment | appointment | write | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | TP Call Log | tp_call_log | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | CRM Call Log | crm_call_log | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | Flow Pilot | flow_pilot | flow_role_eligible | deny | enforced |
| Agent outside the team (Agent, team OTHER) | HD Ticket | ticket_a | read | deny | enforced |
| Agent outside the team (Agent, team OTHER) | HD Ticket | ticket_a | list | deny | enforced |
| Agent outside the team (Agent, team OTHER) | HD Ticket | ticket_a | escalation_recipient | deny | enforced |
| Agent outside the team (Agent, team OTHER) | HD Ticket | ticket_a | join_call | deny | enforced |
| Agent outside the team (Agent, team OTHER) | HD Ticket | ticket_other | read | allow | enforced |
| Agent outside the team (Agent, team OTHER) | Comment | comment_a | read | deny | enforced |
| Agent outside the team (Agent, team OTHER) | ToDo | todo | read | deny | enforced |
| Agent outside the team (Agent, team OTHER) | Appointment | appointment | read | allow | enforced |
| Agent Manager (team FD) | HD Ticket | ticket_a | join_call | deny | enforced |
| Agent Manager (team FD) | Flow Pilot | flow_pilot | flow_role_eligible | deny | enforced |
| Agent Manager (team FD) | AI Management Proposal | any | read | allow | enforced |
| AI Team Supervisor (Nod-only, team FD) | HD Ticket | ticket_a | read | deny (gap: S1-7) | gap |
| AI Team Supervisor (Nod-only, team FD) | HD Ticket | ticket_other | read | deny | enforced |
| AI Team Supervisor (Nod-only, team FD) | Event | event | read | deny | enforced |
| AI Team Supervisor (Nod-only, team FD) | Appointment | appointment | read | deny | enforced |
| AI Team Supervisor (Nod-only, team FD) | AI Session | any | read | deny | enforced |
| AI Team Supervisor (Nod-only, team FD) | Flow Pilot | flow_pilot | flow_role_eligible | allow | enforced |
| AI Operations Manager (mis.mgr) | HD Ticket | ticket_a | read | deny | enforced |
| AI Operations Manager (mis.mgr) | HD Ticket | ticket_b | read | deny | enforced |
| AI Operations Manager (mis.mgr) | HD Ticket | ticket_other | read | deny | enforced |
| AI Operations Manager (mis.mgr) | HD Ticket | ticket_a | list | deny | enforced |
| AI Operations Manager (mis.mgr) | AI Operation | any | read | allow | enforced |
| AI Operations Manager (mis.mgr) | AI Action Log | any | read | allow | enforced |
| AI Operations Manager (mis.mgr) | AI Session | any | read | deny | enforced |
| AI Operations Manager (mis.mgr) | Flow Pilot | flow_pilot | flow_role_eligible | allow | enforced |
| Sales User | CRM Call Log | crm_call_log | read | allow | enforced |
| Sales User | CRM Call Log | crm_call_log | export | allow (gap: S1-7) | gap |
| Sales User | HD Ticket | ticket_a | read | deny | enforced |
| System Manager | HD Ticket | ticket_a | read | deny | enforced |
| System Manager | Comment | comment_a | read | deny | enforced |
| System Manager | Contact | contact_b | read | allow | enforced |
| System Manager | TP Call Log | tp_call_log | read | allow | enforced |
| System Manager | CRM Call Log | crm_call_log | read | allow | enforced |
| System Manager | Appointment | appointment | read | allow | enforced |
| System Manager | Event | event | read | allow | enforced |
| System Manager | ToDo | todo | read | allow | enforced |
| System Manager | Flow Pilot | flow_pilot | flow_role_eligible | deny | enforced |
| System Manager | Role | acc_flow_pilot_role | role_exists | deny | enforced |
| AI Receptionist | HD Ticket | ticket_a | read | deny | enforced |
| AI Receptionist | HD Ticket | ticket_a | list | deny | enforced |
| AI Receptionist | Comment | comment_a | read | deny | enforced |
| AI Receptionist | Contact | contact_b | read | deny | enforced |
| AI Receptionist | Contact | contact_b | list | deny | enforced |
| AI Receptionist | TP Call Log | tp_call_log | read | deny | enforced |
| AI Receptionist | TP Call Log | tp_call_log | write | deny | enforced |
| AI Receptionist | CRM Call Log | crm_call_log | read | deny | enforced |
| AI Receptionist | Appointment | appointment | read | deny | enforced |
| AI Receptionist | Event | event | read | deny | enforced |
| AI Receptionist | ToDo | todo | read | deny | enforced |
| AI Receptionist | AI Operation | any | read | deny | enforced |
| AI Receptionist | AI Operation Event | any | read | deny | enforced |
| AI Receptionist | AI Action Log | any | read | deny | enforced |
| AI Receptionist | AI Settings | any | read | deny | enforced |
| AI Receptionist | AI Session | any | read | deny | enforced |
| AI Receptionist | AI Verification Challenge | any | read | deny | enforced |
| AI Receptionist | AI Management Proposal | any | read | deny | enforced |
| AI Receptionist | AI Event Delivery | any | read | deny | enforced |
| AI Receptionist | AI Automation Settings | any | read | deny | enforced |
| AI Receptionist | AI Confirmation | any | read | deny | enforced |
| AI Receptionist | AI Handoff Grant | any | read | deny | enforced |
| AI Trusted Runtime | HD Ticket | ticket_a | read | deny | enforced |
| AI Trusted Runtime | HD Ticket | ticket_a | list | deny | enforced |
| AI Trusted Runtime | Comment | comment_a | read | deny | enforced |
| AI Trusted Runtime | Contact | contact_b | read | deny | enforced |
| AI Trusted Runtime | Contact | contact_b | list | deny | enforced |
| AI Trusted Runtime | TP Call Log | tp_call_log | read | deny | enforced |
| AI Trusted Runtime | TP Call Log | tp_call_log | write | deny | enforced |
| AI Trusted Runtime | CRM Call Log | crm_call_log | read | deny | enforced |
| AI Trusted Runtime | Appointment | appointment | read | deny | enforced |
| AI Trusted Runtime | Event | event | read | deny | enforced |
| AI Trusted Runtime | ToDo | todo | read | deny | enforced |
| AI Trusted Runtime | AI Operation | any | read | deny | enforced |
| AI Trusted Runtime | AI Operation Event | any | read | deny | enforced |
| AI Trusted Runtime | AI Action Log | any | read | deny | enforced |
| AI Trusted Runtime | AI Settings | any | read | deny | enforced |
| AI Trusted Runtime | AI Session | any | read | deny | enforced |
| AI Trusted Runtime | AI Verification Challenge | any | read | deny | enforced |
| AI Trusted Runtime | AI Management Proposal | any | read | deny | enforced |
| AI Trusted Runtime | AI Event Delivery | any | read | deny | enforced |
| AI Trusted Runtime | AI Automation Settings | any | read | deny | enforced |
| AI Trusted Runtime | AI Confirmation | any | read | deny | enforced |
| AI Trusted Runtime | AI Handoff Grant | any | read | deny | enforced |
| AI Automation (n8n) | HD Ticket | ticket_a | read | deny | enforced |
| AI Automation (n8n) | HD Ticket | ticket_a | list | deny | enforced |
| AI Automation (n8n) | Comment | comment_a | read | deny | enforced |
| AI Automation (n8n) | Contact | contact_b | read | deny | enforced |
| AI Automation (n8n) | Contact | contact_b | list | deny | enforced |
| AI Automation (n8n) | TP Call Log | tp_call_log | read | deny | enforced |
| AI Automation (n8n) | TP Call Log | tp_call_log | write | deny | enforced |
| AI Automation (n8n) | CRM Call Log | crm_call_log | read | deny | enforced |
| AI Automation (n8n) | Appointment | appointment | read | deny | enforced |
| AI Automation (n8n) | Event | event | read | deny | enforced |
| AI Automation (n8n) | ToDo | todo | read | deny | enforced |
| AI Automation (n8n) | AI Operation | any | read | deny | enforced |
| AI Automation (n8n) | AI Operation Event | any | read | deny | enforced |
| AI Automation (n8n) | AI Action Log | any | read | deny | enforced |
| AI Automation (n8n) | AI Settings | any | read | deny | enforced |
| AI Automation (n8n) | AI Session | any | read | deny | enforced |
| AI Automation (n8n) | AI Verification Challenge | any | read | deny | enforced |
| AI Automation (n8n) | AI Management Proposal | any | read | deny | enforced |
| AI Automation (n8n) | AI Event Delivery | any | read | deny | enforced |
| AI Automation (n8n) | AI Automation Settings | any | read | deny | enforced |
| AI Automation (n8n) | AI Confirmation | any | read | deny | enforced |
| AI Automation (n8n) | AI Handoff Grant | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Operation | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Operation Event | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Action Log | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Settings | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Session | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Verification Challenge | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Management Proposal | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Event Delivery | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Automation Settings | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Confirmation | any | read | deny | enforced |
| D-05 Front Desk Agent (Agent, team FD) | AI Handoff Grant | any | read | deny | enforced |
| Guest A (HD Customer) | AI Operation | any | read | deny | enforced |
| Guest A (HD Customer) | AI Operation Event | any | read | deny | enforced |
| Guest A (HD Customer) | AI Action Log | any | read | deny | enforced |
| Guest A (HD Customer) | AI Settings | any | read | deny | enforced |
| Guest A (HD Customer) | AI Session | any | read | deny | enforced |
| Guest A (HD Customer) | AI Verification Challenge | any | read | deny | enforced |
| Guest A (HD Customer) | AI Management Proposal | any | read | deny | enforced |
| Guest A (HD Customer) | AI Event Delivery | any | read | deny | enforced |
| Guest A (HD Customer) | AI Automation Settings | any | read | deny | enforced |
| Guest A (HD Customer) | AI Confirmation | any | read | deny | enforced |
| Guest A (HD Customer) | AI Handoff Grant | any | read | deny | enforced |
| System Manager | AI Operation | any | read | allow | enforced |
| System Manager | AI Operation Event | any | read | allow | enforced |
| System Manager | AI Action Log | any | read | allow | enforced |
| System Manager | AI Settings | any | read | allow | enforced |
| System Manager | AI Session | any | read | allow | enforced |
| System Manager | AI Verification Challenge | any | read | allow | enforced |
| System Manager | AI Management Proposal | any | read | allow | enforced |
| System Manager | AI Event Delivery | any | read | allow | enforced |
| System Manager | AI Automation Settings | any | read | allow | enforced |
| System Manager | AI Confirmation | any | read | allow | enforced |
| System Manager | AI Handoff Grant | any | read | allow | enforced |

## Deferred to later tasks

| Item | Deferred to |
| --- | --- |
| Guest portal user can place a call (call panel and call token) | S2-4 |
| Guest portal user cannot set priority, team or agent on a ticket | S3-5 |
| Guest portal session is not verification (PACKET check 8) | S3-5 |
| No bell, indicator or join for an agent outside Front Desk | S1-9 and S2-3 |
| AI doctype list cells (get_list needs a record; AI doctypes are read at doctype level here) | S3-5 |
| Supervisor reads HD Ticket ticket_a: plan allow, native Desk read refused (gap kept) | S1-7 |
| Sales exports CRM Call Log: plan deny, export allowed today (gap kept) | S1-7 |
