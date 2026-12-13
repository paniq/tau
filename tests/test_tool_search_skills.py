"""Tool discovery (BM25 ranking) and skill loading."""

import os
import shutil
import tempfile
import unittest

from tau.coding_agent import skills as skills_module
from tau.coding_agent import tool_search


def document(name, text, namespace_text=None):
    doc = {"name": name, "text": text}
    if namespace_text is not None:
        doc["namespace_text"] = namespace_text
    return doc


class RankingTest(unittest.TestCase):
    def test_no_query_or_no_documents_ranks_nothing(self):
        docs = [document("read", "read a file")]
        self.assertEqual(tool_search.rank_documents("", docs, 5), [])
        self.assertEqual(tool_search.rank_documents("file", [], 5), [])
        self.assertEqual(tool_search.rank_documents("file", docs, 0), [])

    def test_a_name_match_beats_a_text_match(self):
        docs = [
            document("grep", "searches file contents"),
            document("other", "a tool that mentions grep once in its description"),
        ]
        ranked = tool_search.rank_documents("grep", docs, 5)
        self.assertEqual(ranked[0], "grep")

    def test_more_matching_terms_rank_higher(self):
        docs = [
            document("alpha", "blender mesh modeling tools for scenes"),
            document("beta", "blender editing only"),
        ]
        ranked = tool_search.rank_documents("blender mesh", docs, 5)
        self.assertEqual(ranked[0], "alpha")

    def test_an_exact_name_query_ranks_that_tool_first(self):
        docs = [
            document("mcp__blender__search_manual_docs", "search the blender manual"),
            document("mcp__blender__render", "render a scene"),
        ]
        ranked = tool_search.rank_documents("render", docs, 5)
        self.assertEqual(ranked[0], "mcp__blender__render")

    def test_the_limit_is_respected_and_unmatched_tools_drop_out(self):
        docs = [
            document("alpha", "needle here"),
            document("beta", "nothing relevant"),
            document("gamma", "also needle"),
        ]
        ranked = tool_search.rank_documents("needle", docs, 2)
        self.assertEqual(len(ranked), 2)
        self.assertNotIn("beta", ranked)

    def test_names_are_tokenized_on_underscores_and_camel_case(self):
        self.assertEqual(tool_search.tokenize("readFile_now"), ["read", "file", "now"])
        self.assertEqual(tool_search.normalize_name("MCP__Blender"), "mcp__blender")
        self.assertEqual(tool_search.normalize_name("Dev-Radius"), "dev_radius")

    def test_stemming_lets_a_plural_query_match(self):
        self.assertEqual(tool_search.stem("boxes"), tool_search.stem("box"))
        docs = [document("list", "lists the files in a directory")]
        self.assertTrue(tool_search.rank_documents("boxes", [document("box", "a box of things")], 5))


class ToolSearchToolTest(unittest.TestCase):
    def test_the_tool_returns_matches_and_activates_them(self):
        activated = []
        searchable = [
            {"name": "mcp__blender__render", "text": "render a blender scene"},
            {"name": "mcp__blender__read_object", "text": "read an object from the scene"},
        ]

        def search_and_load(query, limit):
            ranked = tool_search.rank_documents(query, searchable, limit)
            activated.extend(ranked)
            return [
                {"name": name, "description": next(d["text"] for d in searchable if d["name"] == name)}
                for name in ranked
            ]

        tool = tool_search.create_tool_search_tool(search_and_load)
        result = tool.execute("c1", {"query": "render", "limit": 1})
        text = "".join(block.text for block in result.content)
        self.assertIn("mcp__blender__render", text)
        self.assertEqual(activated, ["mcp__blender__render"])

    def test_an_empty_result_says_so(self):
        tool = tool_search.create_tool_search_tool(lambda query, limit: [])
        result = tool.execute("c1", {"query": "zzz"})
        text = "".join(block.text for block in result.content)
        self.assertTrue(text.strip())


class SkillLoadingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tau-skills-")
        self.agent_dir = os.path.join(self.tmp, "agent")
        self.cwd = os.path.join(self.tmp, "project")
        os.makedirs(self.agent_dir)
        os.makedirs(self.cwd)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_skill(self, directory, name, body, frontmatter=None):
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "SKILL.md")
        front = frontmatter if frontmatter is not None else f"name: {name}\ndescription: {name} skill\n"
        with open(path, "w") as handle:
            handle.write(f"---\n{front}---\n\n{body}\n")
        return path

    def test_a_skill_directory_is_discovered(self):
        self.write_skill(os.path.join(self.agent_dir, "skills", "demo"), "demo", "Do the thing.")
        result = skills_module.load_skills(self.cwd, agent_dir=self.agent_dir, trusted=True)
        names = [skill.name for skill in result.skills]
        self.assertIn("demo", names)

    def test_the_prompt_block_lists_name_location_and_description(self):
        self.write_skill(os.path.join(self.agent_dir, "skills", "demo"), "demo", "Do the thing.")
        result = skills_module.load_skills(self.cwd, agent_dir=self.agent_dir, trusted=True)
        prompt = skills_module.format_skills_for_prompt(result.skills)
        self.assertIn("<available_skills>", prompt)
        self.assertIn("demo", prompt)
        self.assertIn("demo skill", prompt)

    def test_untrusted_projects_do_not_load_project_skills(self):
        self.write_skill(os.path.join(self.cwd, ".tau", "skills", "local"), "local", "Project skill.")
        trusted = skills_module.load_skills(self.cwd, agent_dir=self.agent_dir, trusted=True)
        untrusted = skills_module.load_skills(self.cwd, agent_dir=self.agent_dir, trusted=False)
        self.assertIn("local", [skill.name for skill in trusted.skills])
        self.assertNotIn("local", [skill.name for skill in untrusted.skills])

    def test_a_skill_without_a_description_is_reported(self):
        directory = os.path.join(self.agent_dir, "skills", "broken")
        os.makedirs(directory)
        with open(os.path.join(directory, "SKILL.md"), "w") as handle:
            handle.write("---\nname: broken\n---\n\nno description\n")
        result = skills_module.load_skills(self.cwd, agent_dir=self.agent_dir, trusted=True)
        self.assertNotIn("broken", [skill.name for skill in result.skills])
        self.assertTrue(result.diagnostics)

    def test_a_skill_may_disable_model_invocation(self):
        self.write_skill(
            os.path.join(self.agent_dir, "skills", "hidden"),
            "hidden",
            "Not for the model.",
            frontmatter="name: hidden\ndescription: hidden skill\ndisable-model-invocation: true\n",
        )
        result = skills_module.load_skills(self.cwd, agent_dir=self.agent_dir, trusted=True)
        skill = next(skill for skill in result.skills if skill.name == "hidden")
        self.assertTrue(skill.disable_model_invocation)


if __name__ == "__main__":
    unittest.main()