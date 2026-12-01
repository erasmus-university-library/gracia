<?xml version="1.0" encoding="UTF-8"?>
<!-- The references of a record: the list that the template references.pt made (a fragment named
     `body`). The heading is the one of the layout (`heading`, `subtitle`). -->
<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
    exclude-result-prefixes="#all">

  <xsl:template match="/request" mode="content">
    <xsl:copy-of select="fragments/fragment[@name = 'body']/node()"/>
  </xsl:template>

</xsl:stylesheet>
