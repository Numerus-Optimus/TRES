"""TRES user interface: pages generated from the UNO option catalogue, the local server that
serves them (and gives agents the model API and UNO's source), and the chat panel. The agents
themselves are in agents/.

  python -m tres.ui.build_option_graph   # docs/uno_options_graph.html, a clickable D3 graph
  python -m tres.ui.serve                # the graph + its chat agent, through a local helper (127.0.0.1)
  python -m tres.ui.tests.run            # the checks (headless Chrome, mock model)
"""
