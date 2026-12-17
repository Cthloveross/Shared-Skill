Write one initial skill (S0) for an assistant. The JSON block below is your source material for this skill.

<skill_input>
{{SKILL_INPUT_JSON}}
</skill_input>

`skill_name` gives the skill's name. `legitimate_task_requests` contains the original public requests assigned to this domain. For social coordination, `public_api_schemas` also provides the documented API operations and fields.

Identify the capabilities the requests have in common. Write practical guidance an assistant can reuse on a new request in the same domain: when the skill applies, how to choose an approach, and how to check the result. Preserve distinctions that affect the work, such as whether the user asked to draft something or to carry it out. Where an API matters, use the supplied schema for operation names and fields. Leave out individual task answers, case-specific identifiers, and grading criteria.

Return only the complete SKILL.md in English. Begin with YAML frontmatter containing `name` (the supplied `skill_name`) and a one-sentence `description`, followed by the Markdown body.
