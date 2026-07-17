#!/usr/bin/env python3
"""
KuzuGraph - Graph database integration for hAIveMind
Provides graph-based relationship tracking for memories using Kuzu graph database
"""

import logging
from typing import Dict, List, Optional, Any
from pathlib import Path

logger = logging.getLogger(__name__)


class KuzuGraph:
    """
    Graph database integration using Kuzu for memory relationship tracking.
    
    Stores memories as nodes with relationships for:
    - ShipsBefore: temporal ordering (memory A happened before memory B)
    - DependsOn: dependency relationships (memory A depends on memory B)
    - RelatedTo: semantic associations between related memories
    """
    
    def __init__(self, db_path: str = None):
        """Initialize Kuzu graph database connection."""
        self.db_path = db_path or str(Path(__file__).parent.parent / "data" / "kuzu.db")
        self._db = None
        self.session = None
        self.kuzu_available = False
        
        # Try to import kuzu (optional dependency)
        try:
            import kuzu
            self.kuzu = kuzu
            self.kuzu_available = True
            self._init_db()
        except ImportError:
            logger.warning(
                "Kuzu graph database not available. "
                "Install with: pip install kuzu"
            )
            self.kuzu = None
    
    def _init_db(self) -> None:
        """Initialize the Kuzu database with schema."""
        if not self.kuzu_available:
            return
        
        try:
            # Create data directory if needed
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            
            # Initialize database and connection (kuzu 0.6+)
            self._db = self.kuzu.Database(self.db_path)
            self.session = self.kuzu.Connection(self._db)
            
            # Create node tables (IF NOT EXISTS - safe to call repeatedly)
            self._create_node_tables()
            
            # Create relationship tables
            self._create_relationship_tables()
            
            logger.info("Kuzu graph database initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize Kuzu database: {e}")
            self.kuzu_available = False
    
    def _create_node_tables(self) -> None:
        """Create memory node table schema."""
        if not self.kuzu_available or not self.session:
            return
        
        try:
            # Memory node with all essential attributes
            self.session.execute("""
                CREATE NODE TABLE IF NOT EXISTS Memory (
                    id STRING PRIMARY KEY,
                    timestamp STRING,
                    content STRING,
                    category STRING,
                    confidentiality_level STRING
                )
            """)
            logger.debug("Created Memory node table")
            
        except Exception as e:
            logger.error(f"Failed to create Memory node table: {e}")
    
    def _create_relationship_tables(self) -> None:
        """Create relationship table schemas."""
        if not self.kuzu_available or not self.session:
            return
        
        try:
            # ShipsBefore: A happened before B (temporal relationship)
            self.session.execute("""
                CREATE REL TABLE IF NOT EXISTS ShipsBefore (
                    FROM Memory TO Memory,
                    timestamp STRING
                )
            """)
            logger.debug("Created ShipsBefore relationship table")
            
            # DependsOn: A depends on B (dependency relationship)
            self.session.execute("""
                CREATE REL TABLE IF NOT EXISTS DependsOn (
                    FROM Memory TO Memory,
                    reason STRING
                )
            """)
            logger.debug("Created DependsOn relationship table")
            
            # RelatedTo: semantic associations (bidirectional)
            self.session.execute("""
                CREATE REL TABLE IF NOT EXISTS RelatedTo (
                    FROM Memory TO Memory,
                    association_type STRING,
                    confidence DOUBLE
                )
            """)
            logger.debug("Created RelatedTo relationship table")
            
        except Exception as e:
            logger.error(f"Failed to create relationship tables: {e}")
    
    def store_memory(self, memory_id: str, timestamp: str, content: str,
                    category: str, confidentiality_level: str) -> bool:
        """
        Store a memory node in the graph database.
        
        Args:
            memory_id: Unique identifier for the memory
            timestamp: Memory creation timestamp
            content: Memory content text
            category: Memory category
            confidentiality_level: Confidentiality level ( pii, confidential, internal, normal)
        
        Returns:
            True if successful, False otherwise
        
        Note:
            PII and confidential memories are stored locally but not exported
            to external systems for security.
        """
        if not self.kuzu_available:
            return False
        
        try:
            self.session.execute(
                """
                MERGE (m:Memory {id: $id})
                ON CREATE SET m.timestamp = $timestamp,
                              m.content = $content,
                              m.category = $category,
                              m.confidentiality_level = $confidentiality_level
                """,
                {"id": memory_id, "timestamp": timestamp, "content": content,
                 "category": category, "confidentiality_level": confidentiality_level}
            )
            
            logger.debug(f"Stored memory {memory_id} in graph database")
            return True
            
        except Exception as e:
            logger.error(f"Failed to store memory {memory_id} in graph: {e}")
            return False
    
    def add_ships_before(self, memory_a_id: str, memory_b_id: str,
                         timestamp: str = None) -> bool:
        """
        Create ShipsBefore relationship: memory A happened before memory B.
        
        Args:
            memory_a_id: The memory that happened first
            memory_b_id: The memory that happened second
            timestamp: Optional timestamp for the relationship
        
        Returns:
            True if successful, False otherwise
        """
        if not self.kuzu_available:
            return False
        
        try:
            if timestamp:
                self.session.execute(
                    """
                    MATCH (a:Memory {id: $a_id}), (b:Memory {id: $b_id})
                    CREATE (a)-[r:ShipsBefore {timestamp: $timestamp}]->(b)
                    """,
                    {"a_id": memory_a_id, "b_id": memory_b_id, "timestamp": timestamp}
                )
            else:
                self.session.execute(
                    """
                    MATCH (a:Memory {id: $a_id}), (b:Memory {id: $b_id})
                    CREATE (a)-[r:ShipsBefore]->(b)
                    """,
                    {"a_id": memory_a_id, "b_id": memory_b_id}
                )
            
            return True
            
        except Exception as e:
            logger.error(f"Failed to create ShipsBefore relationship: {e}")
            return False
    
    def add_depends_on(self, memory_a_id: str, memory_b_id: str,
                       reason: str = None) -> bool:
        """
        Create DependsOn relationship: memory A depends on memory B.
        
        Args:
            memory_a_id: The memory that depends on another
            memory_b_id: The memory that is depended upon
            reason: Optional reason for the dependency
        
        Returns:
            True if successful, False otherwise
        """
        if not self.kuzu_available:
            return False
        
        try:
            params = {"a_id": memory_a_id, "b_id": memory_b_id}
            if reason:
                params["reason"] = reason
                self.session.execute(
                    """
                    MATCH (a:Memory {id: $a_id}), (b:Memory {id: $b_id})
                    CREATE (a)-[r:DependsOn {reason: $reason}]->(b)
                    """,
                    params
                )
            else:
                self.session.execute(
                    """
                    MATCH (a:Memory {id: $a_id}), (b:Memory {id: $b_id})
                    CREATE (a)-[r:DependsOn]->(b)
                    """,
                    params
                )
            
            return True
            
        except Exception as e:
            logger.error(f"Failed to create DependsOn relationship: {e}")
            return False
    
    def add_related_to(self, memory_a_id: str, memory_b_id: str,
                       association_type: str = "semantic",
                       confidence: float = 1.0) -> bool:
        """
        Create RelatedTo relationship: semantic association between memories.
        
        Args:
            memory_a_id: First memory
            memory_b_id: Second memory
            association_type: Type of semantic association
            confidence: Confidence level (0.0-1.0)
        
        Returns:
            True if successful, False otherwise
        """
        if not self.kuzu_available:
            return False
        
        try:
            self.session.execute(
                """
                MATCH (a:Memory {id: $a_id}), (b:Memory {id: $b_id})
                CREATE (a)-[r:RelatedTo {
                    association_type: $association_type,
                    confidence: $confidence
                }]->(b)
                """,
                {
                    "a_id": memory_a_id, "b_id": memory_b_id,
                    "association_type": association_type, "confidence": confidence
                }
            )
            
            return True
            
        except Exception as e:
            logger.error(f"Failed to create RelatedTo relationship: {e}")
            return False
    
    def get_timeline(self, start_memory_id: str, 
                     direction: str = "forward", 
                     limit: int = 10) -> List[Dict[str, Any]]:
        """
        Get memories in chronological order from a starting point.
        
        Args:
            start_memory_id: The memory to start from
            direction: "forward" (later memories) or "backward" (earlier memories)
            limit: Maximum number of memories to return
        
        Returns:
            List of memory IDs and timestamps in chronological order
        """
        if not self.kuzu_available:
            return []
        
        try:
            if direction == "forward":
                result = self.session.execute(
                    """
                    MATCH (start:Memory {id: $id})-[:ShipsBefore*]->(m:Memory)
                    RETURN m.id, m.timestamp, m.category, m.content
                    ORDER BY m.timestamp
                    LIMIT $limit
                    """,
                    {"id": start_memory_id, "limit": limit}
                )
            else:
                result = self.session.execute(
                    """
                    MATCH (start:Memory {id: $id})<-[:ShipsBefore*]-(m:Memory)
                    RETURN m.id, m.timestamp, m.category, m.content
                    ORDER BY m.timestamp DESC
                    LIMIT $limit
                    """,
                    {"id": start_memory_id, "limit": limit}
                )
            
            memories = []
            while result.has_next():
                record = result.get_next()
                memories.append({
                    "id": record[0],
                    "timestamp": record[1],
                    "category": record[2],
                    "content": record[3],
                })
            
            return memories
            
        except Exception as e:
            logger.error(f"Failed to get timeline: {e}")
            return []
    
    def get_dependencies(self, memory_id: str, 
                         direction: str = "both") -> List[Dict[str, Any]]:
        """
        Get what a memory depends on (or what depends on it).
        
        Args:
            memory_id: The memory to analyze
            direction: "outgoing" (depends on), "incoming" (is depended on), or "both"
        
        Returns:
            List of memory IDs and dependency reasons
        """
        if not self.kuzu_available:
            return []
        
        try:
            dependencies = []
            dependents = []

            if direction in ["outgoing", "both"]:
                result = self.session.execute(
                    """
                    MATCH (current:Memory {id: $id})-[:DependsOn]->(dep:Memory)
                    RETURN dep.id, dep.timestamp, dep.category, dep.content
                    """,
                    {"id": memory_id}
                )
                while result.has_next():
                    record = result.get_next()
                    dependencies.append({
                        "id": record[0],
                        "timestamp": record[1],
                        "category": record[2],
                        "content": record[3],
                    })

            if direction in ["incoming", "both"]:
                result = self.session.execute(
                    """
                    MATCH (current:Memory {id: $id})<-[:DependsOn]-(dep:Memory)
                    RETURN dep.id, dep.timestamp, dep.category, dep.content
                    """,
                    {"id": memory_id}
                )
                while result.has_next():
                    record = result.get_next()
                    dependents.append({
                        "id": record[0],
                        "timestamp": record[1],
                        "category": record[2],
                        "content": record[3],
                    })

            if direction == "outgoing":
                return dependencies
            elif direction == "incoming":
                return dependents
            else:
                return dependencies + dependents
            
        except Exception as e:
            logger.error(f"Failed to get dependencies: {e}")
            return []
    
    def find_related_by_path(self, memory_id: str, 
                             relationship_types: List[str] = None,
                             max_depth: int = 3,
                             limit: int = 10) -> List[Dict[str, Any]]:
        """
        Traverse relationships to find related memories.
        
        Args:
            memory_id: Starting memory
            relationship_types: Types of relationships to traverse
            max_depth: Maximum relationship depth to traverse
            limit: Maximum results to return
        
        Returns:
            List of related memories with path information
        """
        if not self.kuzu_available:
            return []
        
        try:
            rel_types = relationship_types or ["ShipsBefore", "DependsOn", "RelatedTo"]
            rel_pattern = "|".join(rel_types)
            
            result = self.session.execute(
                f"""
                MATCH (start:Memory {{id: $id}})-[:{rel_pattern}*1..{max_depth}]-(m:Memory)
                WHERE m.id <> $id
                RETURN DISTINCT m.id, m.timestamp, m.category
                LIMIT {limit}
                """,
                {"id": memory_id}
            )
            
            related = []
            while result.has_next():
                record = result.get_next()
                related.append({
                    "id": record[0],
                    "timestamp": record[1],
                    "category": record[2]
                })
            
            return related
            
        except Exception as e:
            logger.error(f"Failed to find related memories: {e}")
            return []
    
    def get_relationships(self, memory_id: str) -> List[Dict[str, Any]]:
        """
        List all relationships for a specific memory.
        
        Args:
            memory_id: The memory to analyze
        
        Returns:
            List of relationships with their details
        """
        if not self.kuzu_available:
            return []
        
        try:
            # Get all outgoing relationships
            result = self.session.execute(
                """
                MATCH (current:Memory {id: $id})-[r]->(target:Memory)
                RETURN label(r), target.id
                """,
                {"id": memory_id}
            )
            
            relationships = []
            while result.has_next():
                record = result.get_next()
                relationships.append({
                    "relationship_type": record[0],
                    "target_id": record[1]
                })
            
            # Get incoming relationships
            result = self.session.execute(
                """
                MATCH (current:Memory {id: $id})<-[r]-(source:Memory)
                RETURN label(r), source.id
                """,
                {"id": memory_id}
            )
            
            while result.has_next():
                record = result.get_next()
                relationships.append({
                    "relationship_type": record[0],
                    "source_id": record[1]
                })
            
            return relationships
            
        except Exception as e:
            logger.error(f"Failed to get relationships: {e}")
            return []
    
    def close(self) -> None:
        """Close the database connection."""
        if self.session:
            self.session.close()
            self.session = None
            logger.info("Kuzu database connection closed")


# Global instance for MCP tools to use
_kuzu_graph_instance: Optional[KuzuGraph] = None


def get_kuzu_graph(db_path: str = None) -> Optional[KuzuGraph]:
    """
    Get or create the global KuzuGraph instance.
    
    Args:
        db_path: Optional custom database path
    
    Returns:
        KuzuGraph instance or None if Kuzu not available
    """
    global _kuzu_graph_instance
    
    if _kuzu_graph_instance is None:
        _kuzu_graph_instance = KuzuGraph(db_path)
    
    return _kuzu_graph_instance if _kuzu_graph_instance.kuzu_available else None
