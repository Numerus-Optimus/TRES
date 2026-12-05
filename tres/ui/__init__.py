"""TRES user interface: pages generated from the UNO option catalogue, the local server that
serves them (and gives agents the model API and UNO's source), and the chat panel. The agents
themselves are in agents/.

  python -m tres.ui.build_frontend       # docs/index.html: the TRES front end (tabs, graph, chat)
  python -m tres.ui.serve                # the graph + its chat agent, through a local helper (127.0.0.1)
  python -m tres.ui.tests.run            # the checks (headless Chrome, mock model)
"""
