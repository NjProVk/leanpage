"""leanpage inside other tools. Each module needs its tool and is imported only by name:

    leanpage.integrations.scrapy      a Scrapy download handler      leanpage[scrapy]
    leanpage.integrations.langchain   a LangChain document loader    leanpage[langchain]
    leanpage.integrations.llamaindex  a LlamaIndex reader            leanpage[llamaindex]
    leanpage.integrations.otel        OpenTelemetry spans            leanpage[otel]

See docs/integrations.md.
"""
