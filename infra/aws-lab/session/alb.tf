# Public HTTPS entry: Application Load Balancer + an ACM certificate for the lab hostname.
# Cloudflare holds the DNS (the validation records and the lab CNAME), so the zone stays managed in one place.
# The CNAME is DNS-only (not proxied): TLS ends at the load balancer with the ACM certificate.

resource "aws_acm_certificate" "lab" {
  domain_name       = var.hostname
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_dns_record" "validation" {
  for_each = {
    for dvo in aws_acm_certificate.lab.domain_validation_options : dvo.domain_name => {
      name    = trimsuffix(dvo.resource_record_name, ".")
      type    = dvo.resource_record_type
      content = trimsuffix(dvo.resource_record_value, ".")
    }
  }

  zone_id = var.zone_id
  name    = each.value.name
  type    = each.value.type
  content = each.value.content
  proxied = false
  ttl     = 60
  comment = "avk lab: ACM validation (removed by avk aws down)"
}

resource "aws_acm_certificate_validation" "lab" {
  certificate_arn         = aws_acm_certificate.lab.arn
  validation_record_fqdns = [for r in cloudflare_dns_record.validation : r.name]
}

resource "aws_lb" "lab" {
  name                       = local.name
  load_balancer_type         = "application"
  internal                   = false
  security_groups            = [aws_security_group.alb.id]
  subnets                    = aws_subnet.public[*].id
  drop_invalid_header_fields = true
  enable_deletion_protection = false
}

resource "aws_lb_target_group" "app" {
  name                 = local.name
  vpc_id               = aws_vpc.lab.id
  target_type          = "ip"
  protocol             = "HTTP"
  port                 = var.container_port
  deregistration_delay = 5 # a lab: do not wait 5 minutes for draining on every roll or destroy

  health_check {
    path                = var.health_path
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.lab.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = aws_acm_certificate_validation.lab.certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
}

resource "cloudflare_dns_record" "lab" {
  zone_id = var.zone_id
  name    = var.hostname
  type    = "CNAME"
  content = aws_lb.lab.dns_name
  proxied = false
  ttl     = 60
  comment = "avk lab: points at the lab load balancer (removed by avk aws down)"
}
