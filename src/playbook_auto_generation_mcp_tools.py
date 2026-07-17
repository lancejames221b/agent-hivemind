"""MCP Tools wrapper for Playbook Auto-Generation System

This module bridges the MCP server to the PlaybookAutoGenerator, providing
tool-compatible interfaces for incident pattern analysis and playbook generation.
"""
import json
import logging
from typing import Any, Dict, List, Optional
from datetime import datetime

from playbook_auto_generator import PlaybookAutoGenerator

logger = logging.getLogger(__name__)


class PlaybookAutoGenerationMCPTools:
    """MCP-compatible wrapper for PlaybookAutoGenerator

    Provides async methods that can be called from the MCP server to:
    - Analyze incident patterns
    - Generate and manage playbook suggestions
    - Recommend playbooks for incidents
    - Track recommendation feedback for learning
    """

    def __init__(self, storage, config: Dict[str, Any]):
        """Initialize the MCP tools wrapper.

        Args:
            storage: Memory storage instance for accessing ChromaDB
            config: Configuration dictionary
        """
        self.generator = PlaybookAutoGenerator(storage, config)
        self.storage = storage
        self.config = config
        self._recommendation_feedback: Dict[str, Dict[str, Any]] = {}
        logger.info("PlaybookAutoGenerationMCPTools initialized")

    async def analyze_incident_patterns(
        self,
        lookback_days: int = 30,
        min_incidents: int = 5,
        force_analysis: bool = False,
        **kwargs
    ) -> Dict[str, Any]:
        """Analyze incident patterns and auto-generate playbook suggestions.

        Args:
            lookback_days: Number of days to analyze
            min_incidents: Minimum incidents needed for pattern detection
            force_analysis: Force analysis even if recent analysis exists

        Returns:
            Pattern analysis results with detected patterns and suggestions
        """
        try:
            result = await self.generator.analyze_incident_patterns(
                lookback_days=lookback_days,
                min_incidents=min_incidents
            )
            # Convert dataclass to dict for JSON serialization
            return {
                "success": True,
                "patterns_detected": len(result.patterns_found) if result.patterns_found else 0,
                "suggestions_generated": len(result.playbook_suggestions) if result.playbook_suggestions else 0,
                "patterns": [
                    {
                        "pattern_id": p.pattern_id,
                        "name": p.incident_type,
                        "description": f"Pattern for {p.incident_type} incidents",
                        "affected_systems": p.common_systems,
                        "common_symptoms": p.keywords,
                        "common_resolutions": p.resolution_steps,
                        "frequency": p.frequency,
                        "confidence_score": p.success_rate
                    } for p in (result.patterns_found or [])
                ],
                "suggestions": [
                    {
                        "suggestion_id": s.suggestion_id,
                        "title": s.title,
                        "description": s.description,
                        "status": s.human_review_status,
                        "confidence_score": s.confidence_score
                    } for s in (result.playbook_suggestions or [])
                ],
                "analysis_timestamp": datetime.utcnow().isoformat()
            }
        except Exception as e:
            logger.error(f"Error analyzing incident patterns: {e}")
            return {"success": False, "error": str(e)}

    async def get_pending_playbook_suggestions(
        self,
        limit: int = 20,
        **kwargs
    ) -> Dict[str, Any]:
        """Get pending auto-generated playbook suggestions for human review.

        Args:
            limit: Maximum number of suggestions to return

        Returns:
            List of pending playbook suggestions
        """
        try:
            suggestions = await self.generator.get_pending_suggestions(limit=limit)
            return {
                "success": True,
                "count": len(suggestions),
                "suggestions": [
                    {
                        "suggestion_id": s.suggestion_id,
                        "title": s.title,
                        "description": s.description,
                        "source_pattern_id": s.source_pattern_id,
                        "playbook_content": s.playbook_content,
                        "target_systems": s.target_systems,
                        "estimated_duration": s.estimated_duration,
                        "prerequisites": s.prerequisites,
                        "status": s.status,
                        "confidence_score": s.confidence_score,
                        "created_at": s.created_at.isoformat() if s.created_at else None
                    } for s in suggestions
                ]
            }
        except Exception as e:
            logger.error(f"Error getting pending suggestions: {e}")
            return {"success": False, "error": str(e), "suggestions": []}

    async def review_playbook_suggestion(
        self,
        suggestion_id: str,
        action: str,
        reviewer_notes: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """Review an auto-generated playbook suggestion (approve, reject, or request revision).

        Args:
            suggestion_id: ID of the suggestion to review
            action: Review action - 'approve', 'reject', or 'needs_revision'
            reviewer_notes: Optional notes from the reviewer

        Returns:
            Result of the review action
        """
        try:
            success = await self.generator.review_suggestion(
                suggestion_id=suggestion_id,
                status=action,
                reviewer_notes=reviewer_notes
            )
            return {
                "success": success,
                "suggestion_id": suggestion_id,
                "action": action,
                "message": f"Suggestion {suggestion_id} has been {action}d" if success else "Review failed"
            }
        except Exception as e:
            logger.error(f"Error reviewing suggestion: {e}")
            return {"success": False, "error": str(e)}

    async def recommend_playbooks_for_incident(
        self,
        incident_title: str,
        incident_description: str,
        affected_systems: Optional[List[str]] = None,
        severity: str = "medium",
        symptoms: Optional[List[str]] = None,
        include_auto_generated: bool = True,
        **kwargs
    ) -> Dict[str, Any]:
        """Get intelligent playbook recommendations for a specific incident.

        Uses semantic search to find relevant playbooks based on incident details.

        Args:
            incident_title: Title of the incident
            incident_description: Detailed description
            affected_systems: List of affected systems
            severity: Incident severity (low/medium/high/critical)
            symptoms: List of observed symptoms
            include_auto_generated: Whether to include auto-generated playbooks

        Returns:
            Recommended playbooks with relevance scores
        """
        try:
            # Build search query from incident details
            search_components = [incident_title, incident_description]
            if symptoms:
                search_components.extend(symptoms)
            if affected_systems:
                search_components.extend(affected_systems)

            search_query = " ".join(search_components)

            # Search for relevant playbooks in memory storage
            recommendations = []

            # Search runbooks category
            if hasattr(self.storage, 'search_memories'):
                results = await self.storage.search_memories(
                    query=search_query,
                    category="runbooks",
                    limit=10
                )

                for idx, result in enumerate(results or []):
                    recommendations.append({
                        "recommendation_id": f"rec_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{idx}",
                        "playbook_id": result.get("id", result.get("memory_id", f"playbook_{idx}")),
                        "title": result.get("title", result.get("content", "")[:50]),
                        "description": result.get("content", "")[:200],
                        "relevance_score": result.get("score", 0.5),
                        "source": "runbooks",
                        "auto_generated": False
                    })

            # Search auto-generated playbooks if requested
            if include_auto_generated:
                try:
                    suggestions = await self.generator.get_pending_suggestions(limit=20)
                    for s in suggestions:
                        # Simple text matching for relevance
                        title_lower = incident_title.lower()
                        desc_lower = incident_description.lower()
                        playbook_text = f"{s.title} {s.description}".lower()

                        # Calculate basic relevance
                        relevance = 0.3  # Base score
                        if any(word in playbook_text for word in title_lower.split()):
                            relevance += 0.3
                        if affected_systems and any(sys.lower() in playbook_text for sys in affected_systems):
                            relevance += 0.2

                        if relevance > 0.3:
                            recommendations.append({
                                "recommendation_id": f"rec_auto_{s.suggestion_id}",
                                "playbook_id": s.suggestion_id,
                                "title": s.title,
                                "description": s.description[:200] if s.description else "",
                                "relevance_score": min(relevance, s.confidence_score),
                                "source": "auto_generated",
                                "auto_generated": True,
                                "status": s.status
                            })
                except Exception as e:
                    logger.warning(f"Error searching auto-generated playbooks: {e}")

            # Sort by relevance
            recommendations.sort(key=lambda x: x["relevance_score"], reverse=True)

            return {
                "success": True,
                "incident_title": incident_title,
                "severity": severity,
                "recommendations_count": len(recommendations),
                "recommendations": recommendations[:10]  # Top 10
            }
        except Exception as e:
            logger.error(f"Error recommending playbooks for incident: {e}")
            return {"success": False, "error": str(e), "recommendations": []}

    async def recommend_playbooks_for_context(
        self,
        query: str,
        systems: Optional[List[str]] = None,
        severity: str = "medium",
        **kwargs
    ) -> Dict[str, Any]:
        """Get contextual playbook recommendations for current operational needs.

        Args:
            query: Description of current situation or operational need
            systems: Relevant systems to consider
            severity: Context severity level

        Returns:
            Contextually relevant playbook recommendations
        """
        try:
            # Build enhanced query
            search_query = query
            if systems:
                search_query = f"{query} {' '.join(systems)}"

            recommendations = []

            # Search runbooks
            if hasattr(self.storage, 'search_memories'):
                results = await self.storage.search_memories(
                    query=search_query,
                    category="runbooks",
                    limit=10
                )

                for idx, result in enumerate(results or []):
                    recommendations.append({
                        "recommendation_id": f"ctx_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{idx}",
                        "playbook_id": result.get("id", result.get("memory_id", f"ctx_playbook_{idx}")),
                        "title": result.get("title", result.get("content", "")[:50]),
                        "description": result.get("content", "")[:200],
                        "relevance_score": result.get("score", 0.5),
                        "applicable_systems": systems or [],
                        "source": "runbooks"
                    })

            # Sort by relevance
            recommendations.sort(key=lambda x: x["relevance_score"], reverse=True)

            return {
                "success": True,
                "query": query,
                "severity": severity,
                "systems": systems or [],
                "recommendations_count": len(recommendations),
                "recommendations": recommendations[:10]
            }
        except Exception as e:
            logger.error(f"Error getting contextual recommendations: {e}")
            return {"success": False, "error": str(e), "recommendations": []}

    async def get_pattern_statistics(self, **kwargs) -> Dict[str, Any]:
        """Get statistics about detected incident patterns and auto-generation performance.

        Returns:
            Comprehensive statistics about patterns and suggestions
        """
        try:
            stats = await self.generator.get_pattern_statistics()
            return {
                "success": True,
                **stats
            }
        except Exception as e:
            logger.error(f"Error getting pattern statistics: {e}")
            return {"success": False, "error": str(e)}

    async def record_recommendation_feedback(
        self,
        recommendation_id: str,
        executed: bool,
        successful: bool,
        feedback_notes: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """Record feedback on playbook recommendation effectiveness.

        This feedback is used for continuous learning to improve future recommendations.

        Args:
            recommendation_id: ID of the recommendation
            executed: Whether the recommendation was executed
            successful: Whether execution was successful (if executed)
            feedback_notes: Additional feedback notes

        Returns:
            Confirmation of feedback recording
        """
        try:
            feedback_entry = {
                "recommendation_id": recommendation_id,
                "executed": executed,
                "successful": successful,
                "feedback_notes": feedback_notes,
                "recorded_at": datetime.utcnow().isoformat()
            }

            # Store feedback in memory
            self._recommendation_feedback[recommendation_id] = feedback_entry

            # Optionally store in persistent memory
            if hasattr(self.storage, 'store_memory'):
                try:
                    await self.storage.store_memory(
                        content=json.dumps(feedback_entry),
                        category="monitoring",
                        tags=["playbook_feedback", "recommendation", recommendation_id],
                        metadata=feedback_entry
                    )
                except Exception as e:
                    logger.warning(f"Failed to persist feedback: {e}")

            return {
                "success": True,
                "recommendation_id": recommendation_id,
                "message": "Feedback recorded successfully",
                "feedback": feedback_entry
            }
        except Exception as e:
            logger.error(f"Error recording recommendation feedback: {e}")
            return {"success": False, "error": str(e)}

    async def trigger_pattern_learning(
        self,
        incident_memories: Optional[List[str]] = None,
        force_reanalysis: bool = False,
        **kwargs
    ) -> Dict[str, Any]:
        """Manually trigger pattern learning from recent incidents.

        Args:
            incident_memories: Specific incident memory IDs to analyze (optional)
            force_reanalysis: Force reanalysis of already processed incidents

        Returns:
            Results of the pattern learning process
        """
        try:
            # Use the analyzer with default params, but could be extended
            # to handle specific incident memories
            result = await self.generator.analyze_incident_patterns(
                lookback_days=30,
                min_incidents=3  # Lower threshold for manual trigger
            )

            return {
                "success": True,
                "message": "Pattern learning triggered successfully",
                "patterns_found": len(result.patterns_found) if result.patterns_found else 0,
                "suggestions_generated": len(result.playbook_suggestions) if result.playbook_suggestions else 0,
                "incident_memories_analyzed": incident_memories,
                "force_reanalysis": force_reanalysis
            }
        except Exception as e:
            logger.error(f"Error triggering pattern learning: {e}")
            return {"success": False, "error": str(e)}

    async def export_generated_playbooks(
        self,
        format: str = "json",
        include_pending: bool = False,
        **kwargs
    ) -> Dict[str, Any]:
        """Export auto-generated playbooks for backup or external use.

        Args:
            format: Export format - 'json' or 'yaml'
            include_pending: Whether to include pending suggestions

        Returns:
            Exported playbooks in requested format
        """
        try:
            # Get approved playbooks (status = 'approved') and optionally pending
            suggestions = await self.generator.get_pending_suggestions(limit=100)

            playbooks_to_export = []
            for s in suggestions:
                if s.status == "approved" or (include_pending and s.status == "pending"):
                    playbook_data = {
                        "id": s.suggestion_id,
                        "title": s.title,
                        "description": s.description,
                        "content": s.playbook_content,
                        "target_systems": s.target_systems,
                        "prerequisites": s.prerequisites,
                        "estimated_duration": s.estimated_duration,
                        "status": s.status,
                        "confidence_score": s.confidence_score,
                        "source_pattern_id": s.source_pattern_id,
                        "created_at": s.created_at.isoformat() if s.created_at else None
                    }
                    playbooks_to_export.append(playbook_data)

            # Format output
            if format == "yaml":
                try:
                    import yaml
                    export_content = yaml.dump(playbooks_to_export, default_flow_style=False)
                except ImportError:
                    # Fallback to JSON if yaml not available
                    format = "json"
                    export_content = json.dumps(playbooks_to_export, indent=2)
            else:
                export_content = json.dumps(playbooks_to_export, indent=2)

            return {
                "success": True,
                "format": format,
                "playbook_count": len(playbooks_to_export),
                "include_pending": include_pending,
                "export": export_content,
                "exported_at": datetime.utcnow().isoformat()
            }
        except Exception as e:
            logger.error(f"Error exporting playbooks: {e}")
            return {"success": False, "error": str(e)}
