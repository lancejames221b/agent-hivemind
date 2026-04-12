#!/usr/bin/env python3
"""
Kuzu MCP Tools - Graph database integration for hAIveMind memory relationships
"""

import logging
from typing import Dict, List, Optional, Any
from mcp.types import Tool

from kuzu_graph import get_kuzu_graph

logger = logging.getLogger(__name__)

KUZU_AVAILABLE = False

try:
    from kuzu_graph import get_kuzu_graph
    KUZU_AVAILABLE = True
except ImportError:
    logger.warning("Kuzu graph database not available - graph tools disabled")


def get_kuzu_tools() -> List[Tool]:
    """
    Get list of Kuzu MCP tools for graph-based memory relationship management.
    
    Returns tools for:
    - Storing memories with graph relationships
    - Querying memory timelines
    - Managing dependencies
    - Finding related memories via graph traversal
    """
    
    tools = []
    
    if not KUZU_AVAILABLE:
        logger.warning("Kuzu not available - no graph tools will be registered")
        return tools
    
    tools = [
        # ====== Store Memory with Graph Relationships ======
        Tool(
            name="store_memory_with_graph",
            description="""
Store a memory in both ChromaDB and the Kuzu graph database with optional relationships.

This tool stores memories in ChromaDB for vector search and adds them to the graph
database for relationship tracking. Use this instead of store_memory when you want
to track semantic or temporal relationships between memories.

RELATIONSHIP TYPES:
- ShipsBefore: Memory A happened before Memory B (temporal ordering)
- DependsOn: Memory A depends on Memory B (dependency chain)
- RelatedTo: Semantic association between related concepts

Example usage:
- After writing code: store_memory_with_graph(..., ships_before="memory_id_123")
- After fixing a bug: store_memory_with_graph(..., depends_on="memory_id_456")
- When noting related context: store_memory_with_graph(..., related_to="memory_id_789")

CONFIDENTIALITY:
- PII/confidential memories are stored in graph but NOT exported to external systems
- Confidentiality levels are respected in all graph operations
            """.strip(),
            inputSchema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "The memory content to store"
                    },
                    "category": {
                        "type": "string",
                        "description": "Memory category (infrastructure, incidents, runbooks, etc.)",
                        "default": "global"
                    },
                    "context": {
                        "type": "string",
                        "description": "Additional context for the memory",
                        "default": ""
                    },
                    "metadata": {
                        "type": "object",
                        "description": "Additional metadata",
                        "default": {}
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tags to apply to the memory",
                        "default": []
                    },
                    "user_id": {
                        "type": "string",
                        "description": "User identifier",
                        "default": "default"
                    },
                    "scope": {
                        "type": "string",
                        "description": "Sharing scope",
                        "default": None
                    },
                    "share_with": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of entities to share with",
                        "default": None
                    },
                    "exclude_from": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of entities to exclude from sharing",
                        "default": None
                    },
                    "sensitive": {
                        "type": "boolean",
                        "description": "Mark as sensitive",
                        "default": False
                    },
                    "confidentiality_level": {
                        "type": "string",
                        "enum": ["normal", "internal", "confidential", "pii"],
                        "description": "Confidentiality level (pii/confidential not exported)",
                        "default": "normal"
                    },
                    # Graph relationships
                    "ships_before": {
                        "type": "string",
                        "description": "Memory ID that this memory ships before (temporal next)",
                        "default": None
                    },
                    "ships_after": {
                        "type": "string",
                        "description": "Memory ID that this memory ships after (temporal previous)",
                        "default": None
                    },
                    "depends_on": {
                        "type": "string",
                        "description": "Memory ID that this memory depends on",
                        "default": None
                    },
                    "related_to": {
                        "type": "string",
                        "description": "Memory ID with semantic association",
                        "default": None
                    },
                    "related_association_type": {
                        "type": "string",
                        "description": "Type of semantic association",
                        "default": "semantic"
                    },
                    "related_confidence": {
                        "type": "number",
                        "description": "Confidence in relationship (0-1)",
                        "default": 1.0
                    }
                },
                "required": ["content", "category"]
            }
        ),
        
        # ====== Get Timeline ======
        Tool(
            name="get_timeline",
            description="""
Get memories in chronological order starting from a given memory.

This queries the graph database to traverse ShipsBefore relationships and return
memories in temporal order. Useful for:
- Reviewing recent actions in sequence
- Understanding the timeline of events
- Finding what happened before or after a specific memory

Example:
- Start from most recent incident → get all incidents in chronological order
- Start from deployment memory → get all post-deployment activities
            """.strip(),
            inputSchema={
                "type": "object",
                "properties": {
                    "start_memory_id": {
                        "type": "string",
                        "description": "Memory ID to start from"
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["forward", "backward"],
                        "description": "Direction to traverse (forward = later, backward = earlier)",
                        "default": "forward"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of memories to return",
                        "default": 10
                    }
                },
                "required": ["start_memory_id"]
            }
        ),
        
        # ====== Get Dependencies ======
        Tool(
            name="get_dependencies",
            description="""
Get dependency relationships for a memory.

Queries the graph database to find:
- What a memory depends on (outgoing DependsOn relationships)
- What memories depend on this one (incoming DependsOn relationships)
- Both (default)

Useful for:
- Understanding the impact of a memory change
- Finding dependencies before modifying code
- Tracing the chain of reasoning or actions
            """.strip(),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "Memory ID to analyze"
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["outgoing", "incoming", "both"],
                        "description": "Direction of dependencies to retrieve",
                        "default": "both"
                    }
                },
                "required": ["memory_id"]
            }
        ),
        
        # ====== Find Related by Path ======
        Tool(
            name="find_related_by_path",
            description="""
Traverse graph relationships to find related memories.

This performs path traversal from a starting memory through the graph to find
related memories via ShipsBefore, DependsOn, and RelatedTo relationships.

Useful for:
- Discovering related contexts without knowing specific memory IDs
- Understanding knowledge graph connectivity
- Finding patterns across related memories
            """.strip(),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "Starting memory ID"
                    },
                    "relationship_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Relationship types to traverse",
                        "default": ["ShipsBefore", "DependsOn", "RelatedTo"]
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Maximum depth of graph traversal",
                        "default": 3
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of related memories to return",
                        "default": 10
                    }
                },
                "required": ["memory_id"]
            }
        ),
        
        # ====== Get Relationships ======
        Tool(
            name="get_relationships",
            description="""
List all relationships for a specific memory.

Returns both incoming and outgoing relationships with their types and properties.
Useful for:
- Understanding how a memory connects to others
- Debugging graph relationships
- Visualizing knowledge graph context
            """.strip(),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "Memory ID to analyze"
                    }
                },
                "required": ["memory_id"]
            }
        )
    ]
    
    return tools


class KuzuMCPTools:
    """MCP tool handlers for Kuzu graph database integration."""
    
    def __init__(self, memory_storage=None, config: Dict[str, Any] = None):
        """
        Initialize Kuzu MCP tools.
        
        Args:
            memory_storage: Optional MemoryStorage instance for ChromaDB operations
            config: Optional configuration dict
        """
        self.memory_storage = memory_storage
        self.config = config or {}
        self._graph = None
        
        if KUZU_AVAILABLE:
            self._graph = get_kuzu_graph()
    
    def is_available(self) -> bool:
        """Check if Kuzu is available."""
        return KUZU_AVAILABLE and self._graph is not None
    
    async def store_memory_with_graph(
        self,
        content: str,
        category: str = "global",
        context: str = "",
        metadata: Dict[str, Any] = None,
        tags: List[str] = None,
        user_id: str = "default",
        scope: str = None,
        share_with: List[str] = None,
        exclude_from: List[str] = None,
        sensitive: bool = False,
        confidentiality_level: str = "normal",
        ships_before: str = None,
        ships_after: str = None,
        depends_on: str = None,
        related_to: str = None,
        related_association_type: str = "semantic",
        related_confidence: float = 1.0
    ) -> Dict[str, Any]:
        """
        Store memory in ChromaDB and create graph relationships.
        
        Args:
            confidentiality_level: Controls export to external systems
        """
        if not self.is_available():
            return {
                "error": "Kuzu graph database not available",
                "chromadb_only": True
            }
        
        # Validate confidentiality level
        valid_levels = ["normal", "internal", "confidential", "pii"]
        if confidentiality_level not in valid_levels:
            confidentiality_level = "normal"
        
        # First store in ChromaDB
        chroma_result = None
        if self.memory_storage:
            memory_id = await self.memory_storage.store_memory(
                content=content,
                category=category,
                context=context,
                metadata=metadata,
                tags=tags,
                user_id=user_id,
                scope=scope,
                share_with=share_with,
                exclude_from=exclude_from,
                sensitive=sensitive,
                confidentiality_level=confidentiality_level
            )
        else:
            # Generate a fake memory_id for standalone testing
            import uuid
            memory_id = str(uuid.uuid4())
        
        # Store in graph database
        from datetime import datetime
        timestamp = datetime.now().isoformat()
        
        graph_success = self._graph.store_memory(
            memory_id=memory_id,
            timestamp=timestamp,
            content=content,
            category=category,
            confidentiality_level=confidentiality_level
        )
        
        # Create graph relationships
        relationships_created = []
        
        if ships_before:
            result = self._graph.add_ships_before(memory_id, ships_before, timestamp)
            if result:
                relationships_created.append(f"ShipsBefore -> {ships_before}")
        
        if ships_after:
            result = self._graph.add_ships_before(ships_after, memory_id, timestamp)
            if result:
                relationships_created.append(f"ShipsBefore <- {ships_after}")
        
        if depends_on:
            result = self._graph.add_depends_on(memory_id, depends_on)
            if result:
                relationships_created.append(f"DependsOn -> {depends_on}")
        
        if related_to:
            result = self._graph.add_related_to(
                memory_id, related_to, related_association_type, related_confidence
            )
            if result:
                relationships_created.append(f"RelatedTo -> {related_to}")
        
        return {
            "status": "success" if graph_success else "partial_success",
            "memory_id": memory_id,
            "chromadb_stored": chroma_result is not None,
            "graph_stored": graph_success,
            "relationships_created": relationships_created,
            "confidentiality_level": confidentiality_level,
            "notes": {
                "pii_confidential": "PII/confidential memories stored locally but not exported"
            } if confidentiality_level in ["pii", "confidential"] else {}
        }
    
    async def get_timeline(
        self, memory_id: str, direction: str = "both", limit: int = 20
    ) -> Dict[str, Any]:
        """Get memories in chronological order from a starting point."""
        if not self.is_available():
            return {"error": "Kuzu graph database not available"}
        
        memories = self._graph.get_timeline(memory_id, direction, limit)
        
        return {
            "memory_id": memory_id,
            "direction": direction,
            "limit": limit,
            "memories": memories,
            "count": len(memories)
        }
    
    async def get_dependencies(
        self, memory_id: str, direction: str = "both", limit: int = 20
    ) -> Dict[str, Any]:
        """Get dependency relationships for a memory."""
        if not self.is_available():
            return {"error": "Kuzu graph database not available"}
        
        result = self._graph.get_dependencies(memory_id, direction)
        
        return {
            "memory_id": memory_id,
            "direction": direction,
            "relationships": result
        }
    
    async def find_related_by_path(
        self, memory_id: str, max_hops: int = 3, limit: int = 20,
        relationship_types: List[str] = None
    ) -> Dict[str, Any]:
        """Traverse graph to find related memories."""
        if not self.is_available():
            return {"error": "Kuzu graph database not available"}
        
        memories = self._graph.find_related_by_path(
            memory_id, relationship_types, max_hops, limit
        )
        
        return {
            "memory_id": memory_id,
            "relationship_types": relationship_types or ["ShipsBefore", "DependsOn", "RelatedTo"],
            "max_hops": max_hops,
            "limit": limit,
            "related_memories": memories,
            "count": len(memories)
        }
    
    async def get_relationships(
        self, memory_id: str
    ) -> Dict[str, Any]:
        """Get all relationships for a memory."""
        if not self.is_available():
            return {"error": "Kuzu graph database not available"}
        
        relationships = self._graph.get_relationships(memory_id)
        
        return {
            "memory_id": memory_id,
            "relationships": relationships,
            "count": len(relationships)
        }


# Singleton instance
_kuzu_mcp_tools_instance = None


def get_kuzu_mcp_tools(memory_storage=None, config: Dict[str, Any] = None) -> Optional[KuzuMCPTools]:
    """
    Get or create the global KuzuMCPTools instance.
    
    Args:
        memory_storage: Optional MemoryStorage instance
        config: Optional configuration
    
    Returns:
        KuzuMCPTools instance or None if Kuzu not available
    """
    global _kuzu_mcp_tools_instance
    
    if not KUZU_AVAILABLE:
        return None
    
    if _kuzu_mcp_tools_instance is None:
        _kuzu_mcp_tools_instance = KuzuMCPTools(memory_storage, config)
    
    return _kuzu_mcp_tools_instance
