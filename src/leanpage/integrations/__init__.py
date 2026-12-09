"""leanpage inside other tools. Each module needs its tool; `import leanpage` imports none
of the tools (the OpenTelemetry hook only looks whether opentelemetry-api is installed):

    leanpage.integrations.scrapy      a Scrapy download handler      leanpage[scrapy]
    leanpage.integrations.langchain   a LangChain document loader    leanpage[langchain]
    leanpage.integrations.llamaindex  a LlamaIndex reader            leanpage[llamaindex]
    leanpage.integrations.otel        OpenTelemetry spans            leanpage[otel]

See docs/integrations.md.
"""
